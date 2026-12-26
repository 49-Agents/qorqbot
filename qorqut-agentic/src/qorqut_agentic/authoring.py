from __future__ import annotations

import base64
import os
import re
from dataclasses import dataclass
from typing import Any, Callable

from .catalog import MANIFEST_NAME, bundle_digest, load_catalog
from .changes import EXTERNAL_ATTRIBUTION, Changes, find_event, insert_event, normalize_attribution, package_ids_of
from .core import LayerContext
from .errors import (AgenticError, ConflictError, InvalidRequestError, NotFoundError, RecoveryConflictError,
                     RecoveryRequiredError, UnsafePathError, ValidationFailedError)
from .files import DiskSource, OverlaySource, SafeTree, split_path
from .layout import AREAS, EDITABLE_AREAS, import_dir, require_editable
from .util import dump_yaml, dumps, ensure, is_id, load_yaml, loads, new_id, sha256_hex

MAX_FILE_BYTES = 16 * 1024 * 1024
MAX_BATCH_BYTES = 64 * 1024 * 1024
MAX_BATCH_FILES = 1000


@dataclass
class FileOp:
    path: str
    action: str  # create, edit or delete
    content: bytes | None = None
    expected_sha256: str | None = None
    mode: int | None = None  # None keeps the file's mode, or is 0o644 for a new file


def file_mode(executable: bool | None) -> int | None:
    return None if executable is None else 0o755 if executable else 0o644


def _is_sha(value):
    return isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value) is not None


def _limit(ok, message, **details):
    ensure(ok, message, AgenticError, code="limit_exceeded", **details)


def _no_conflict(ok, message, path, reason, **more):
    ensure(ok, message, ConflictError, conflicts=[{"path": path, "reason": reason, **more}])


def _check_fields(item, at, *more):
    ensure(isinstance(item, dict), f"{at} must be an object")
    unknown = set(item) - {"path", "content", "content_base64", "executable", *more}
    ensure(not unknown, f"{at} has unknown field(s): {sorted(unknown)}")


def _content(item, index):
    at = f"changes[{index}]"
    ensure(("content" in item) != ("content_base64" in item), f"{at} needs exactly one of content or content_base64")
    if "content" in item:
        ensure(isinstance(item["content"], str), f"{at}.content must be a string")
        return item["content"].encode("utf-8")
    try:
        if isinstance(item["content_base64"], str):
            return base64.b64decode(item["content_base64"], validate=True)
    except ValueError:
        pass
    raise InvalidRequestError(f"{at}.content_base64 is not valid base64")


def parse_changes(changes: Any) -> list[FileOp]:
    ensure(isinstance(changes, list) and changes, "changes must be a non-empty list")
    _limit(len(changes) <= MAX_BATCH_FILES, f"at most {MAX_BATCH_FILES} file changes per batch", limit=MAX_BATCH_FILES)
    ops: dict[str, FileOp] = {}
    for index, item in enumerate(changes):
        at = f"changes[{index}]"
        _check_fields(item, at, "op", "expected_sha256")
        action, path, expected, executable = map(item.get, ("op", "path", "expected_sha256", "executable"))
        ensure(action in ("create", "edit", "delete"), f"{at}.op must be create, edit or delete")
        split_path(path, field=f"{at}.path")
        ensure(path not in ops, f"{at} repeats path {path!r}; one change per path per batch")
        if action == "create":
            ensure(expected is None, f"{at}: create expects the path to be absent; omit expected_sha256")
        else:
            ensure(_is_sha(expected), f"{at}.expected_sha256 is required (64 lowercase hex characters)")
        content = None
        if action == "delete":
            ensure(not {"content", "content_base64", "executable"} & set(item), f"{at}: delete takes no content")
        else:
            content = _content(item, index)
            _limit(len(content) <= MAX_FILE_BYTES, f"{at} is larger than {MAX_FILE_BYTES} bytes", path=path,
                   limit=MAX_FILE_BYTES)
        ensure(isinstance(executable, bool | None), f"{at}.executable must be a boolean")
        ops[path] = FileOp(path, action, content, expected, file_mode(executable))
    _limit(sum(len(op.content or b"") for op in ops.values()) <= MAX_BATCH_BYTES,
           f"batch content exceeds {MAX_BATCH_BYTES} bytes", limit=MAX_BATCH_BYTES)
    return list(ops.values())


def read_snapshot(snapshot: Any) -> dict[str, tuple[bytes, int]]:
    """``{path in the package: (bytes, mode)}`` of a folder or of a list of files."""
    ensure(isinstance(snapshot, dict) and len(snapshot) == 1 and set(snapshot) <= {"directory", "files"},
           "snapshot must be {\"directory\": <absolute path>} or {\"files\": [...]}")
    files = _snapshot_folder(snapshot["directory"]) if "directory" in snapshot else _snapshot_list(snapshot["files"])
    ensure(files, "the snapshot is empty", ValidationFailedError, issues=["no files"])
    _limit(sum(len(data) for data, _ in files.values()) <= MAX_BATCH_BYTES,
           f"snapshot content exceeds {MAX_BATCH_BYTES} bytes", limit=MAX_BATCH_BYTES)
    return files


def _snapshot_folder(folder):
    ensure(isinstance(folder, str) and os.path.isabs(folder), "snapshot.directory must be an absolute path")
    ensure(os.path.isdir(folder) and not os.path.islink(folder), f"snapshot.directory is not a directory: {folder}")
    # The tree's own walk leaves Git's files out; an import refuses them.
    for parent, folders, names in os.walk(folder):
        for name in (*folders, *names):
            split_path(os.path.relpath(os.path.join(parent, name), folder).replace(os.sep, "/"), field="snapshot path")
    tree, total = SafeTree(folder), 0
    files: dict[str, tuple[bytes, int]] = {}
    for rel, kind in tree.walk():
        ensure(kind == "file", f"snapshot contains a {kind}: {rel}", UnsafePathError, path=rel)
        data = tree.read(rel, max_bytes=MAX_FILE_BYTES)
        ensure(data is not None, "snapshot changed while reading", ConflictError, path=rel)
        files[rel] = data, tree.mode(rel) or 0o644
        total += len(data)
        _limit(len(files) <= MAX_BATCH_FILES and total <= MAX_BATCH_BYTES, "snapshot exceeds authoring limits")
    return files


def _snapshot_list(items):
    ensure(isinstance(items, list), "snapshot.files must be a list")
    _limit(len(items) <= MAX_BATCH_FILES, f"snapshot has more than {MAX_BATCH_FILES} files", limit=MAX_BATCH_FILES)
    files: dict[str, tuple[bytes, int]] = {}
    for index, item in enumerate(items):
        at = f"snapshot.files[{index}]"
        _check_fields(item, at)
        path = item.get("path")
        split_path(path, field=f"{at}.path")
        ensure(path not in files, f"snapshot.files repeats path {path!r}")
        ensure(isinstance(item.get("executable", False), bool), f"{at}.executable must be a boolean")
        data = _content(item, index)
        _limit(len(data) <= MAX_FILE_BYTES, f"snapshot file is larger than {MAX_FILE_BYTES} bytes: {path}", path=path,
               limit=MAX_FILE_BYTES)
        files[path] = data, file_mode(item.get("executable", False))
    return files


def _below(files, folder):
    return {rel: entry for rel, entry in sorted(files.items()) if rel.startswith(folder + "/")}


def package_revision(files: dict[str, Any], package_dir: str) -> str:
    return bundle_digest((rel, entry.sha256) for rel, entry in _below(files, package_dir).items())


def _package_folder(catalog, package_id):
    """Where an editable package is, or would be made."""
    package = catalog.packages.get(package_id)
    folder = package.dir if package else import_dir(package_id)
    require_editable([f"{folder}/{MANIFEST_NAME}"])
    return folder


def _check_package_id(package_id):
    ensure(is_id(package_id), "package_id is not a valid ID", field="package_id")


def _check_revision(base, package_id, folder, expected):
    current = package_revision(base.files, folder)
    _no_conflict(current == expected, f"package {package_id!r} changed since revision {expected}", folder,
                 "revision_mismatch", expected_package_revision=expected, current_package_revision=current)
    return current


def _parse_manifest(data, problem):
    try:
        return load_yaml(data.decode("utf-8"))
    except ValueError as exc:
        raise ValidationFailedError(f"{problem}: {exc}", details={"issues": [str(exc)]}) from exc


def _open_manifest(base, catalog, package_id, expected):
    _check_package_id(package_id)
    path = f"{_package_folder(catalog, package_id)}/{MANIFEST_NAME}"
    current = base.files.get(path)
    if current is None:
        raise NotFoundError(f"package {package_id!r} has no {MANIFEST_NAME}", details={"package_id": package_id})
    _no_conflict(current.sha256 == expected, f"the manifest of {package_id!r} changed since it was read", path,
                 "hash_mismatch", expected_sha256=expected, current_sha256=current.sha256)
    manifest = _parse_manifest(base.read(path), f"the manifest of {package_id!r} cannot be edited")
    ensure(isinstance(manifest, dict) and isinstance(manifest.get("entries"), list),
           f"the manifest of {package_id!r} has no entries list", ValidationFailedError,
           issues=["entries is not a list"])
    return path, manifest


def _write_manifest(path, manifest, expected):
    return FileOp(path, "edit", dump_yaml(manifest).encode("utf-8"), expected)


def _changed_entries(before, after):
    result = []
    for ref in sorted({*before.entries, *after.entries}):
        old, new = before.get(ref), after.get(ref)
        if old != new:
            result.append({"ref": ref, "state": "added" if old is None else "removed" if new is None else "changed",
                           "revision": new and new.revision, "bundle_revision": new and new.bundle_revision})
    return result


class Authoring:
    def __init__(self, ctx: LayerContext, changes: Changes) -> None:
        self.ctx = ctx
        self.changes = changes

    def apply(self, attribution: dict[str, Any], changes: list[dict[str, Any]], dry_run: bool = False) -> dict[str, Any]:
        ops = parse_changes(changes)
        return self._run("apply", attribution, lambda base, catalog: (ops, {}), dry_run=dry_run)

    def _restore(self, attribution: dict[str, Any], change: dict[str, Any], mode: int | None) -> dict[str, Any]:
        """Roll one file back, even to a catalog that is not valid."""
        ops = parse_changes([change])
        ops[0].mode = ops[0].mode if mode is None else mode
        return self._run("apply", attribution, lambda base, catalog: (ops, {}), restore=True)

    def import_package(self, attribution: dict[str, Any], package_id: str, snapshot: dict[str, Any],
                       manifest: dict[str, Any] | None = None, provenance: dict[str, Any] | None = None,
                       expected_package_revision: str | None = None, dry_run: bool = False) -> dict[str, Any]:
        """Make a package equal to ``snapshot``, which also deletes what the snapshot lacks."""
        _check_package_id(package_id)
        files = read_snapshot(snapshot)
        digest = bundle_digest((rel, sha256_hex(data)) for rel, (data, _) in files.items())
        count = len(files)
        if manifest is not None:
            ensure(isinstance(manifest, dict), "manifest must be an object")
            ensure(MANIFEST_NAME not in files,
                   f"supply the manifest either as {MANIFEST_NAME} in the snapshot or as manifest, not both")
            files[MANIFEST_NAME] = dump_yaml(manifest).encode("utf-8"), 0o644
        ensure(MANIFEST_NAME in files, f"the snapshot has no {MANIFEST_NAME}; supply one or pass manifest",
               ValidationFailedError, issues=[f"missing {MANIFEST_NAME}"])
        if provenance is not None:
            ensure(isinstance(provenance, dict), "provenance must be an object")
            data, mode = files[MANIFEST_NAME]
            stored = _parse_manifest(data, f"{MANIFEST_NAME} could not be read")
            ensure(isinstance(stored, dict), f"{MANIFEST_NAME} must be a mapping", ValidationFailedError,
                   issues=["not a mapping"])
            stored["source"] = {**dict(stored.get("source") or {}), **provenance, "snapshot_digest": digest,
                                "file_count": count}
            files[MANIFEST_NAME] = dump_yaml(stored).encode("utf-8"), mode

        def build(base, catalog):
            # An invalid or ambiguous protected package reserves its id too.
            present = {"/".join(rel.split("/")[:2]) for rel in (*base.files, *base.special)}
            require_editable(f"{area}/{package_id}/{MANIFEST_NAME}" for area in AREAS
                             if area not in EDITABLE_AREAS and f"{area}/{package_id}" in present)
            folder = _package_folder(catalog, package_id)
            existing = _below(base.files, folder)
            current = package_revision(existing, folder) if existing else None
            if existing:
                _no_conflict(expected_package_revision is not None,
                             f"package {package_id!r} already exists; pass its current revision to update it", folder,
                             "package_exists", current_package_revision=current)
                _check_revision(base, package_id, folder, expected_package_revision)
            else:
                _no_conflict(expected_package_revision is None,
                             f"package {package_id!r} does not exist, so there is no revision to update", folder, "missing")
            ops = []
            for rel, (data, mode) in sorted(files.items()):
                old = existing.pop(f"{folder}/{rel}", None)
                if old is None or old.sha256 != sha256_hex(data):
                    ops.append(FileOp(f"{folder}/{rel}", "edit" if old else "create", data, old and old.sha256,
                                      file_mode(bool(mode & 0o100))))
            ops += [FileOp(path, "delete", expected_sha256=old.sha256) for path, old in existing.items()]
            return ops, {"package_id": package_id, "mode": "update" if current else "create",
                         "previous_package_revision": current, "snapshot_digest": digest, "file_count": len(files),
                         "provenance": provenance}

        return {**self._run("import", attribution, build, dry_run=dry_run), "snapshot_digest": digest}

    def update_entry(self, attribution: dict[str, Any], package_id: str, entry: dict[str, Any],
                     expected_manifest_sha256: str, content: str | None = None, content_base64: str | None = None,
                     expected_sha256: str | None = None, dry_run: bool = False) -> dict[str, Any]:
        ensure(isinstance(entry, dict) and is_id(entry.get("id")), "entry must be an object with a valid id")
        ensure(_is_sha(expected_manifest_sha256), "expected_manifest_sha256 is required")
        given = {key: value for key, value in (("content", content), ("content_base64", content_base64))
                 if value is not None}
        ensure(len(given) < 2, "give content or content_base64, not both")
        data = _content(given, 0) if given else None
        ensure(expected_sha256 is None or _is_sha(expected_sha256), "expected_sha256 must be 64 lowercase hex characters")

        def build(base, catalog):
            path, manifest = _open_manifest(base, catalog, package_id, expected_manifest_sha256)
            entries = manifest["entries"]
            index = next((at for at, item in enumerate(entries) if item.get("id") == entry["id"]), len(entries))
            created = index == len(entries)
            merged = {**({} if created else entries[index]), **entry}
            entries[index:index + 1] = [merged]
            ops = [_write_manifest(path, manifest, expected_manifest_sha256)]
            if data is not None:
                ensure(isinstance(merged.get("path"), str), "entry.path is required to write content")
                split_path(merged["path"], field="entry.path")
                target = f"{os.path.dirname(path)}/{merged['path']}"
                current = base.files.get(target)
                if current is None:
                    _no_conflict(expected_sha256 is None, "the entry file does not exist", target, "missing",
                                 expected_sha256=expected_sha256)
                else:
                    _no_conflict(expected_sha256 is not None,
                                 "the entry file exists; pass its expected_sha256 to replace it", target, "already_exists",
                                 current_sha256=current.sha256)
                ops.append(FileOp(target, "edit" if current else "create", data, expected_sha256))
            return ops, {"package_id": package_id, "entry_id": entry["id"], "created_entry": created}

        return self._run("update_entry", attribution, build, dry_run=dry_run)

    def remove_entry(self, attribution: dict[str, Any], package_id: str, entry_id: str, expected_manifest_sha256: str,
                     delete_files: bool = False, expected_bundle_revision: str | None = None,
                     dry_run: bool = False) -> dict[str, Any]:
        """``delete_files`` also deletes the files that no other entry uses."""
        ensure(_is_sha(expected_manifest_sha256), "expected_manifest_sha256 is required")
        ensure(not delete_files or _is_sha(expected_bundle_revision),
               "expected_bundle_revision is required when delete_files is true")
        ref = f"{package_id}/{entry_id}"

        def build(base, catalog):
            path, manifest = _open_manifest(base, catalog, package_id, expected_manifest_sha256)
            kept = [item for item in manifest["entries"] if item.get("id") != entry_id]
            ensure(len(kept) < len(manifest["entries"]), f"entry {ref} is not in the manifest", NotFoundError, ref=ref)
            manifest["entries"] = kept
            ops = [_write_manifest(path, manifest, expected_manifest_sha256)]
            if delete_files:
                target = catalog.get(ref)
                if target is None:
                    raise NotFoundError(f"entry {ref} is not a valid catalog entry, so its files cannot be resolved",
                                        details={"ref": ref})
                _no_conflict(target.bundle_revision == expected_bundle_revision,
                             f"entry {ref} changed since bundle revision {expected_bundle_revision}", target.root_path,
                             "revision_mismatch", expected_bundle_revision=expected_bundle_revision,
                             current_bundle_revision=target.bundle_revision)
                used = set().union(*(other.file_paths for name, other in catalog.entries.items() if name != ref))
                ops += [FileOp(name, "delete", expected_sha256=base.files[name].sha256)
                        for name in sorted(target.file_paths - used)]
            return ops, {"package_id": package_id, "entry_id": entry_id, "deleted_files": delete_files}

        return self._run("remove_entry", attribution, build, dry_run=dry_run)

    def remove_package(self, attribution: dict[str, Any], package_id: str, expected_package_revision: str,
                       dry_run: bool = False) -> dict[str, Any]:
        _check_package_id(package_id)
        ensure(_is_sha(expected_package_revision), "expected_package_revision is required")

        def build(base, catalog):
            folder = _package_folder(catalog, package_id)
            existing = _below(base.files, folder)
            ensure(existing, f"package {package_id!r} does not exist", NotFoundError, package_id=package_id)
            current = _check_revision(base, package_id, folder, expected_package_revision)
            return ([FileOp(path, "delete", expected_sha256=entry.sha256) for path, entry in existing.items()],
                    {"package_id": package_id, "previous_package_revision": current})

        return self._run("remove_package", attribution, build, dry_run=dry_run)

    def _run(self, kind: str, attribution: dict[str, Any], build: Callable[..., tuple], *, dry_run: bool = False,
            restore: bool = False) -> dict[str, Any]:
        """Check, journal, write and record one change under the exclusive lock.

        ``build(base, catalog)`` returns the file operations, the details of the change and, if any, more source refs."""
        ctx = self.ctx
        author = normalize_attribution(attribution, trust=ctx.attribution_source)
        with ctx.writing():
            base = DiskSource(ctx.tree)
            before = load_catalog(base)
            ops, details, *refs = build(base, before)
            sizes = [len(op.content or b"") for op in ops]
            _limit(len(ops) <= MAX_BATCH_FILES and sum(sizes) <= MAX_BATCH_BYTES, "batch exceeds authoring limits")
            _limit(max(sizes, default=0) <= MAX_FILE_BYTES, "file exceeds authoring limits")
            for op in ops:
                ctx.tree.kind(op.path)  # refuses a linked parent before the area is judged
            require_editable(op.path for op in ops)
            if not dry_run:
                self._record_unobserved({op.path for op in ops})
            files, unchanged = self._plan(ops)
            after = load_catalog(OverlaySource(base, {item["path"]: item["after_content"] for item in files}))
            known = {issue.key() for issue in before.errors()}
            introduced = [issue.to_dict() for issue in after.errors() if issue.key() not in known]
            ensure(restore or not introduced, "the change would make the catalog invalid; nothing was written",
                   ValidationFailedError, issues=introduced, changed=False)
            entries = _changed_entries(before, after)
            result = {
                "dry_run": dry_run,
                "files": [{key: item[key] for key in ("path", "action", "before_sha256", "after_sha256")} for item in files],
                "unchanged": unchanged, "entries": entries, "catalog_revision": after.revision,
                "warnings": [issue.to_dict() for issue in after.issues if issue.severity == "warning"],
                "changed": False, "change": None}
            if dry_run or not files:
                return result
            author["source_refs"] += sum(refs, [])
            change_id = self._journal(kind, author, files, [item["ref"] for item in entries], details)
            try:
                for item in files:
                    self._write(item)
                    ctx.hook("after_file_write", change_id=change_id, path=item["path"])
                ctx.hook("before_finalize", change_id=change_id)
                return {**result, "changed": True, "change": self.finalize(change_id)}
            except Exception as exc:
                cause = f"{type(exc).__name__}: {exc}"
                raise RecoveryRequiredError(f"the batch was only partly applied ({cause}); run recover", details={
                    "pending_change_ids": [change_id], "cause": cause}) from exc

    def _state(self, path):
        kind = self.ctx.tree.kind(path)
        entry = self.ctx.tree.digest(path) if kind == "file" else None
        return kind, entry and entry.sha256

    def _record_unobserved(self, paths):
        """What was edited outside the layer gets a change of its own before these files are changed."""
        with self.ctx.store.reader() as conn:
            known = dict(map(tuple, conn.execute("SELECT path, sha256 FROM inventory")))
        stale = {path for path in paths if self._state(path)[1] != known.get(path)}
        if stale:
            self.changes.scan_locked(EXTERNAL_ATTRIBUTION, paths=stale)

    def _plan(self, ops):
        """``(rows of pending_files to be, paths that already are as wanted)``."""
        tree, paths = self.ctx.tree, {op.path for op in ops}
        conflicts, planned, unchanged = [], [], []
        for op in ops:
            parts = split_path(op.path)
            parents = ("/".join(parts[:depth]) for depth in range(1, len(parts)))
            blocker = next((parent for parent in parents if parent in paths or tree.kind(parent) == "file"), None)
            kind = None if blocker else tree.kind(op.path)
            current = tree.read(op.path) if kind == "file" else None
            sha = None if current is None else sha256_hex(current)
            problem = None
            if blocker:
                problem = {"reason": "parent_is_file", "parent": blocker}
            elif kind not in ("file", "missing"):
                problem = {"reason": f"is_{kind}"}
            elif op.action == "create":
                if sha:
                    problem = {"reason": "already_exists", "current_sha256": sha}
            elif sha is None:
                problem = {"reason": "missing", "expected_sha256": op.expected_sha256}
            elif sha != op.expected_sha256:
                problem = {"reason": "hash_mismatch", "expected_sha256": op.expected_sha256, "current_sha256": sha}
            if problem:
                conflicts.append({"path": op.path, **problem})
            elif op.action == "edit" and op.content == current and op.mode in (None, tree.mode(op.path)):
                unchanged.append(op.path)
            else:
                planned.append({
                    "path": op.path, "action": op.action, "before_sha256": sha,
                    "after_sha256": None if op.content is None else sha256_hex(op.content), "before_content": current,
                    "after_content": op.content, "mode": 0o644 if op.action == "create" and op.mode is None else op.mode})
        ensure(not conflicts, "the files changed since they were read; nothing was written", ConflictError,
               conflicts=conflicts, changed=False)
        return planned, unchanged

    def _journal(self, kind, author, files, refs, details):
        change_id = new_id("chg")
        with self.ctx.store.transaction() as conn:
            conn.execute("INSERT INTO pending_changes(change_id, created_at, kind, attribution, package_ids, entry_refs, "
                         "details) VALUES (?,?,?,?,?,?,?)",
                         (change_id, self.ctx.now(), kind, dumps(author),
                          dumps(package_ids_of([item["path"] for item in files])), dumps(sorted(refs)), dumps(details)))
            conn.executemany(
                "INSERT INTO pending_files(change_id, ordinal, path, action, before_sha256, after_sha256, before_content, "
                "after_content, mode) VALUES (:change_id, :ordinal, :path, :action, :before_sha256, :after_sha256, "
                ":before_content, :after_content, :mode)",
                [{**item, "change_id": change_id, "ordinal": ordinal} for ordinal, item in enumerate(files)])
        self.ctx.hook("after_journal", change_id=change_id)
        return change_id

    def _expect(self, path, allowed, message):
        kind, sha = self._state(path)
        ensure(kind in ("file", "missing") and sha in allowed, message, RecoveryConflictError, path=path,
               current_sha256=sha)

    def _write(self, item):
        self._expect(item["path"], (item["before_sha256"], item["after_sha256"]),
                     "file changed after the batch was recorded")
        if item["action"] == "delete":
            self.ctx.tree.delete(item["path"])
        else:
            self.ctx.tree.write_atomic(item["path"], bytes(item["after_content"]), mode=item["mode"])

    @staticmethod
    def _pending_files(conn, change_id):
        return conn.execute("SELECT * FROM pending_files WHERE change_id = ? ORDER BY ordinal", (change_id,)).fetchall()

    def finalize(self, change_id: str) -> dict[str, Any]:
        with self.ctx.store.transaction() as conn:
            pending = conn.execute("SELECT * FROM pending_changes WHERE change_id = ?", (change_id,)).fetchone()
            files = [{**dict(row), "size": len(row["after_content"] or b"")} for row in self._pending_files(conn, change_id)]
            for item in files:
                self._expect(item["path"], (item["after_sha256"],), "file changed before its event could be finalized")
            insert_event(conn, change_id=change_id, created_at=pending["created_at"], kind=pending["kind"],
                         attribution=loads(pending["attribution"]), files=files, entry_refs=loads(pending["entry_refs"]),
                         details=loads(pending["details"]))
            for table in ("pending_files", "pending_changes"):
                conn.execute(f"DELETE FROM {table} WHERE change_id = ?", (change_id,))
            return find_event(conn, change_id)

    def _pending(self):
        result = []
        with self.ctx.store.reader() as conn:
            for change in conn.execute("SELECT * FROM pending_changes ORDER BY created_at, change_id").fetchall():
                files = []
                for row in self._pending_files(conn, change["change_id"]):
                    try:
                        kind, sha = self._state(row["path"])
                    except UnsafePathError:
                        kind, sha = "symlink", None
                    state = "conflict"
                    if kind in ("file", "missing"):
                        state = {row["before_sha256"]: "pending", row["after_sha256"]: "applied"}.get(sha, state)
                    files.append({"path": row["path"], "action": row["action"], "state": state, "current_sha256": sha,
                                  "before_sha256": row["before_sha256"], "after_sha256": row["after_sha256"]})
                result.append({"change_id": change["change_id"], "kind": change["kind"], "created_at": change["created_at"],
                               "actor_id": loads(change["attribution"])["actor_id"], "files": files})
        return result

    def recovery_status(self) -> dict[str, Any]:
        with self.ctx.store.lock(exclusive=False):
            pending = self._pending()
        return {"required": bool(pending),
                "resolvable": all(item["state"] != "conflict" for change in pending for item in change["files"]),
                "pending": pending}

    def recover(self) -> dict[str, Any]:
        store, tree = self.ctx.store, self.ctx.tree
        with store.lock(exclusive=True):
            pending = self._pending()
            files = [{"change_id": change["change_id"], **item} for change in pending for item in change["files"]]
            require_editable(item["path"] for item in files)
            conflicts = [item for item in files if item["state"] == "conflict"]
            ensure(not conflicts, "an affected file matches neither its recorded before nor after content; nothing was changed",
                   RecoveryConflictError, conflicts=conflicts)
            events = []
            for change in pending:
                with store.reader() as conn:
                    rows = self._pending_files(conn, change["change_id"])
                for row, item in zip(rows, change["files"]):
                    if item["state"] == "pending":
                        self._write(row)
                events.append(self.finalize(change["change_id"]))
            return {"recovered": bool(pending), "changes": events, "removed_temp_files": tree.sweep_temp_files()}
