"""The phases that a receipt records: ``intent`` names a private staging folder; the tree is built there and its inodes are recorded
(``staged``); a rename that never replaces anything publishes it (``published``), or the destination was taken and the staged tree
is removed (``abandoned``). Only the recorded inodes prove that a tree is this receipt's; any other is neither adopted nor deleted."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
import errno
from functools import partial
from pathlib import Path
import stat

from qorqut_operations.contracts import DomainError
from qorqut_system import private_files
from qorqut_system.errors import UnsupportedSystem

from . import safe_io
from .directory_layout import checked_values, layout_hash
from .receipts import ApplyReceipts

UNTOUCHED, STAGED, PUBLISHED, UNCERTAIN = "untouched", "staged", "published", "uncertain"
SCAN_LIMIT = 256
_open = partial(safe_io.walk, durable=True)


@dataclass(frozen=True)
class RegisteredDirectoryTarget:
    """``staging_root`` is private, on the filesystem of ``root`` and outside the target."""

    root: Path
    relative_path: str
    staging_root: Path

    def resolve(self) -> Path:
        path = safe_io.below(self.root, self.relative_path, "directory")
        root, staging = Path(self.root).absolute(), Path(self.staging_root).absolute()
        if ".." in staging.parts or "\0" in str(staging):
            raise DomainError("invalid_configuration", "The directory staging area must be an explicit absolute path")
        if path == root or staging in (root, path, *path.parents) or path in staging.parents:
            raise DomainError("invalid_configuration", "The directory staging area overlaps the registered target")
        return path


def _stuck(disposition, message, recovery, **details):
    return DomainError("apply_incomplete", message, details={"disposition": disposition, "recovery": recovery, **details})


def _occupied():
    return DomainError("revision_conflict", "The directory already exists; an existing directory is never adopted",
                       details={"disposition": "destination_occupied"})


def _lstat(folder, name):
    try:
        return private_files.stat_entry(folder, name)
    except FileNotFoundError:
        return None


def _exists(path):
    try:
        with _open(path.parent) as folder:
            return _lstat(folder, path.name) is not None
    except FileNotFoundError:
        return False


def _scan(folder):
    """``({relative path: identity}, [anything else])``, with the directory itself as "."."""
    found, others = {}, []

    def visit(descriptor, prefix, own):
        info = private_files.stat_folder(descriptor)
        uid, gid = private_files.ownership_of(info)
        found[own] = {"dev": info.st_dev, "ino": info.st_ino, "mode": stat.S_IMODE(info.st_mode), "uid": uid, "gid": gid,
                      "nlink": info.st_nlink}
        for name in sorted(private_files.list_entries(descriptor)):
            child = None
            if len(found) + len(others) < SCAN_LIMIT:
                entry = _lstat(descriptor, name)
                if entry is not None and stat.S_ISDIR(entry.st_mode):
                    try:
                        child = private_files.open_child_folder(descriptor, name)
                    except OSError:
                        pass
            if child is None:
                others.append(prefix + name)
                continue
            try:
                visit(child, f"{prefix}{name}/", prefix + name)
            finally:
                child.close()

    visit(folder, "", ".")
    return found, others


def _compare(parent, name, proof):
    """``absent``, ``match``, or how the entry differs from the recorded tree: ``replaced`` or ``unexpected_contents``."""
    info = _lstat(parent, name)
    if info is None:
        return "absent"
    if not stat.S_ISDIR(info.st_mode):
        return "replaced"
    try:
        folder = private_files.open_child_folder(parent, name)
    except OSError:
        return "replaced"
    try:
        found, others = _scan(folder)
    finally:
        folder.close()
    recorded = {item["path"]: {key: value for key, value in item.items() if key != "path"} for item in proof}
    if any(found["."][key] != recorded["."][key] for key in ("dev", "ino")):
        return "replaced"
    return "match" if found == recorded and not others else "unexpected_contents"


def _compare_at(path, proof):
    try:
        with _open(path.parent) as folder:
            return _compare(folder, path.name, proof)
    except FileNotFoundError:
        return "absent"


def _rename_exclusive(source, name, destination, new_name):
    try:
        private_files.rename_entry_exclusive(source, name, new_name, target_folder=destination)
    except UnsupportedSystem:
        raise DomainError("invalid_configuration", "This host cannot publish a directory without replacing") from None
    except OSError as error:
        if error.errno in (errno.EINVAL, errno.ENOSYS, errno.EOPNOTSUPP, errno.ENOTSUP):
            raise DomainError("invalid_configuration", "This filesystem cannot publish a directory without replacing") from None
        raise


@contextmanager
def _descend(folder, relative):
    with ExitStack() as opened:
        for part in filter(None, relative.split("/")):
            folder = private_files.open_child_folder(folder, part)
            opened.callback(folder.close)
        yield folder


def _remove_children(root, layout, *, missing_ok=False):
    for path in sorted(layout, reverse=True):
        head, _, tail = path.rpartition("/")
        try:
            with _descend(root, head) as holder:
                private_files.remove_folder(holder, tail)
        except FileNotFoundError:
            if not missing_ok:
                raise


def observe_directory(target: RegisteredDirectoryTarget) -> str | None:
    path = target.resolve()
    try:
        with _open(path.parent) as parent:
            info = _lstat(parent, path.name)
            if info is None:
                return None
            if stat.S_ISLNK(info.st_mode):
                raise DomainError("forbidden", "Registered directory target is a symbolic link")
            if not stat.S_ISDIR(info.st_mode):
                return layout_hash((), (".",))
            with _descend(parent, path.name) as folder:
                found, others = _scan(folder)
    except FileNotFoundError:
        return None
    return layout_hash(found.keys() - {"."}, others)


class DirectoryEffects:
    """``phase(resource, name)`` is told each durable step."""

    def __init__(self, database, phase: Callable[[object, str], None]):
        self.database, self.phase = database, phase

    def entry(self, receipt_id, change) -> dict:
        with self.database.read() as uow:
            return ApplyReceipts(uow).get(receipt_id)["progress_json"].get(ApplyReceipts.progress_key(change.resource), {})

    def _advance(self, receipt_id, change, phase, **state):
        with self.database.transaction() as uow:
            ApplyReceipts(uow).record_progress(receipt_id, ApplyReceipts.progress_key(change.resource), {"phase": phase, **state})
        self.phase(change.resource, phase)

    @staticmethod
    def _places(target, state):
        destination, proof = target.resolve(), state["identity"]
        return _compare_at(Path(target.staging_root, state["staging"]), proof), _compare_at(destination, proof)

    def condition(self, receipt_id, change, target) -> str:
        state = self.entry(receipt_id, change)
        phase = state.get("phase")
        if phase in (None, "abandoned"):
            return UNTOUCHED
        if phase == "intent":
            return UNCERTAIN if _exists(Path(target.staging_root, state["staging"])) else UNTOUCHED
        staged, placed = self._places(target, state)
        if staged == "absent" and placed == "match":
            return PUBLISHED
        return STAGED if phase != "published" and staged == "match" and placed in ("absent", "replaced") else UNCERTAIN

    def verify(self, target, state):
        if state.get("phase") != "published" or not state.get("identity"):
            raise DomainError("apply_incomplete", "The directory has no recorded publication")
        _, placed = self._places(target, state)
        if placed != "match":
            raise DomainError("revision_conflict", "The published directory no longer matches its recorded identity",
                              details={"disposition": self._disposition(placed)})

    @staticmethod
    def _disposition(placed):
        return "unexpected_contents" if placed == "unexpected_contents" else "target_replaced"

    def apply(self, receipt_id, change, target):
        layout, destination = checked_values(change.values), target.resolve()
        state = self.entry(receipt_id, change)
        phase, name = state.get("phase"), state.get("staging")
        if phase == "published":
            return self.verify(target, state)
        if phase == "abandoned":
            raise _occupied()
        if phase == "staged" and state.get("identity"):
            return self._resume_staged(receipt_id, change, target, destination, state, layout)
        if phase not in (None, "intent"):
            raise _stuck("unrecognized_progress", "The directory progress is not recognized", "inspect_receipt")
        if phase and _exists(Path(target.staging_root, name)):
            raise _stuck("unproven_staging", "Directory staging was interrupted before its identity was recorded; it cannot be "
                         "proven, adopted or removed", "inspect_and_remove_staging", staging=name, destination=target.relative_path)
        if _exists(destination):
            raise _occupied()
        if not phase:
            name = f"{receipt_id}-{ApplyReceipts.progress_key(change.resource)[:16]}"
            self._advance(receipt_id, change, "intent", staging=name)
        with self._opened(target, destination) as (staging, parent):
            if _lstat(parent, destination.name) is not None:
                raise _occupied()
            self._stage(receipt_id, change, target, staging, parent, name, destination.name, layout)

    @staticmethod
    @contextmanager
    def _opened(target, destination):
        with _open(Path(target.staging_root), create=True) as staging, _open(destination.parent, create=True) as parent:
            if private_files.stat_folder(staging).st_dev != private_files.stat_folder(parent).st_dev:
                raise DomainError("invalid_configuration", "The directory staging area is not on the destination filesystem")
            yield staging, parent

    def _stage(self, receipt_id, change, target, staging, parent, name, leaf, layout):
        try:
            private_files.make_folder(staging, name)
        except FileExistsError:
            raise _stuck("unproven_staging", "A staging directory already exists without a recorded identity",
                         "inspect_and_remove_staging", staging=name, destination=target.relative_path) from None
        root = private_files.open_child_folder(staging, name)
        try:
            try:
                self._build(root, layout)
            except BaseException:
                try:  # made by this process just now, so it needs no proof
                    _remove_children(root, layout, missing_ok=True)
                    private_files.remove_folder(staging, name)
                except OSError:
                    pass
                raise
            private_files.sync_folder(staging)
            self.phase(change.resource, "built")
            found, others = _scan(root)
            if others:
                raise _stuck("unexpected_contents", "The directory tree holds entries beyond its prepared layout",
                             "inspect_and_remove_staging")
            proof = [{"path": path, **found[path]} for path in sorted(found)]
            self._advance(receipt_id, change, "staged", staging=name, identity=proof, after_hash=change.values["after_hash"])
            self._publish(receipt_id, change, staging, parent, name, leaf, proof, layout)
        finally:
            root.close()

    @staticmethod
    def _build(root, layout):
        with ExitStack() as opened:
            folders = {"": root}
            for path in layout:
                head, _, tail = path.rpartition("/")
                private_files.make_folder(folders[head], tail)
                folders[path] = private_files.open_child_folder(folders[head], tail)
                opened.callback(folders[path].close)
            for path in sorted(folders, reverse=True):
                private_files.sync_folder(folders[path])

    def _publish(self, receipt_id, change, staging, parent, name, leaf, proof, layout):
        try:
            _rename_exclusive(staging, name, parent, leaf)
        except FileExistsError:
            self._abandon(receipt_id, change, staging, name, proof, layout)
            raise _occupied() from None
        private_files.sync_folder(parent)
        private_files.sync_folder(staging)
        self.phase(change.resource, "renamed")
        self._confirm(receipt_id, change, parent, name, leaf, proof)

    def _confirm(self, receipt_id, change, parent, name, leaf, proof):
        placed = _compare(parent, leaf, proof)
        if placed != "match":
            raise _stuck(self._disposition(placed), "The published directory does not match its recorded identity",
                         "inspect_destination", destination=leaf)
        self._advance(receipt_id, change, "published", staging=name, identity=proof, verified=True,
                      after_hash=change.values["after_hash"])

    def _resume_staged(self, receipt_id, change, target, destination, state, layout):
        staged, placed = self._places(target, state)
        proof, name, leaf = state["identity"], state["staging"], destination.name
        if staged == "match" and placed == "absent":
            with self._opened(target, destination) as (staging, parent):
                self._publish(receipt_id, change, staging, parent, name, leaf, proof, layout)
        elif staged == "match":
            with _open(Path(target.staging_root)) as staging:
                self._abandon(receipt_id, change, staging, name, proof, layout)
            raise _occupied()
        elif staged != "absent":
            raise _stuck("staging_changed", "The recorded staging directory changed before publication",
                         "inspect_and_remove_staging", staging=name, destination=target.relative_path)
        elif placed == "match":
            with _open(destination.parent) as parent:
                self._confirm(receipt_id, change, parent, name, leaf, proof)
        elif placed == "absent":
            raise _stuck("staging_missing", "The recorded staging directory is gone and nothing was published",
                         "inspect_staging_and_destination", staging=name, destination=target.relative_path)
        else:
            raise _stuck(self._disposition(placed), "The destination is not the directory this application published",
                         "inspect_destination", destination=target.relative_path)

    def _abandon(self, receipt_id, change, staging, name, proof, layout):
        if _compare(staging, name, proof) != "match":
            raise _stuck("staging_changed", "The recorded staging directory changed; it will not be removed",
                         "inspect_and_remove_staging", staging=name)
        with _descend(staging, name) as root:
            _remove_children(root, layout)
        private_files.remove_folder(staging, name)
        private_files.sync_folder(staging)
        self._advance(receipt_id, change, "abandoned")

    def release(self, receipt_id, change, target):
        """Leaves nothing of this receipt behind, or raises ``apply_incomplete``."""
        condition = self.condition(receipt_id, change, target)
        if condition == STAGED:
            state = self.entry(receipt_id, change)
            with _open(Path(target.staging_root)) as staging:
                self._abandon(receipt_id, change, staging, state["staging"], state["identity"], checked_values(change.values))
        elif condition != UNTOUCHED:
            raise DomainError("apply_incomplete", "Application has file effects; claims must remain for recovery")


def move_directory(source, destination) -> None:
    source, destination = Path(source), Path(destination)
    with _open(source.parent) as old_parent, _open(destination.parent, create=True) as new_parent:
        occupied = DomainError("revision_conflict", "Something already exists where the folder would move to")
        if _lstat(new_parent, destination.name) is not None:
            raise occupied
        info = _lstat(old_parent, source.name)
        if info is None or not stat.S_ISDIR(info.st_mode):
            raise DomainError("not_found", "The folder to move does not exist")
        try:
            _rename_exclusive(old_parent, source.name, new_parent, destination.name)
        except FileExistsError:
            raise occupied from None
        private_files.sync_folder(old_parent)
        private_files.sync_folder(new_parent)
