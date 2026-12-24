"""A plain copy of a stopped installation's folder, as the restore command reads it (``storage.restore``).

The copy is only read. It has no list of digests, so what is checked is what the copy says about itself: its path, the signs
of unfinished work, the database, every registered document and artifact, and that each file is the same when read twice.
"""
from contextlib import closing
from datetime import UTC, datetime
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat

from qorqut_operations.contracts import DomainError
from qorqut_operations.storage.database import Database
from qorqut_system import private_files

from qorqut.bootstrap.extension_change import change_path
from qorqut.bootstrap.extension_install import require_complete
from qorqut.bootstrap.legacy_selection import effective_selection
from qorqut.composition.assembly import host_assembly
from qorqut.instance_paths import InstancePathError, InstancePaths
from qorqut.migration.snapshots import _digest
from qorqut.service.changes import ChangeFeed
from . import installation_parts, maintenance_gate
from .recovery import _restore_staging, _verification_copy, authored_inventory, snapshot_database

UNFINISHED = ("The copy was made while Qorqbot ran, or while an update, a backup or a restore was not finished. It cannot be "
              "restored. Use another copy or a backup.")


def _unfinished(sign):
    return DomainError("invalid_backup", UNFINISHED, details={"sign": sign})


def _failed_look(error):
    raise error


class PlainCopy:
    """``folder`` is the copy of the whole Qorqbot folder, or of its ``instance`` folder."""

    noun = "copy"

    def __init__(self, paths, folder):
        folder = Path(os.path.realpath(folder))
        self.paths, self.folder = paths, folder / "instance" if (folder / "instance/operations").is_dir() else folder
        self.package = self.folder.parent if self.folder != folder else None
        if not (self.folder / "operations").is_dir():
            raise DomainError("not_found", f"There is no copy of a Qorqbot folder at {folder}")
        home = paths.instance_root
        if self.folder == home or self.folder in home.parents or home in self.folder.parents:
            raise DomainError("invalid_restore", "The copy must lie outside the installation's own folder")
        try:
            self.source = InstancePaths(self.folder, {})
        except InstancePathError as error:
            raise DomainError("invalid_backup", f"The copy cannot be read: {error}") from error

    def check(self, require_release):
        """Read all that must be right before anything is placed."""
        installation_parts.require_needed(self.source)
        if self.package is not None:
            from qorqut.owner_settings import _payload_version
            require_release(_payload_version(self.package))
        binding = json.loads((self.folder / "config/agentic-layer.json").read_text(encoding="utf-8"))
        if binding.get("root") != str(self.paths.agentic_root):
            original = Path(str(binding.get("root"))).parent.parent
            raise DomainError("restore_other_root", f"This copy belongs to the folder {original}. It can only be restored there.",
                              details={"original": str(original)})
        self._finished()
        database = self.source.database
        self.date = datetime.fromtimestamp(database.stat().st_mtime, UTC).date().isoformat()
        with private_files.temporary_folder(prefix="qorqut-restore-check-") as folder:
            held = _verification_copy(database, _digest(database), Path(folder))
            with closing(sqlite3.connect(held)) as connection:
                connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            self._store(held).validate_snapshot(held)
            self._open_as_saved(held)
            # Registered documents and artifacts, each against its digest. A changed document is named and comes back as it
            # is: the copy may be all that is left, and Qorqbot runs with such a document.
            changed = []
            authored_inventory(held, self.source, skip_external_workers=True, original=self.paths.operations, changed=changed)
        self.bytes = sum(size for _, _, size in self._entries())
        return {"complete": True, "created_at": self.date, "contents": {}, "left_out": [], "not_recognised": [], "not_saved": [],
                "working": [], "changed_documents": changed}

    def _finished(self):
        """Refuse the signs that something was not finished in the folder that was copied."""
        if sign := maintenance_gate.unfinished_restore(self.source):
            raise _unfinished(sign)
        try:
            require_complete(self.source)
        except DomainError as error:
            raise _unfinished("config/extension-install.json") from error
        for path in (change_path(self.source), self.folder / "config/.agentic-layer.pending"):
            if os.path.lexists(path):
                raise _unfinished(path.relative_to(self.folder).as_posix())

    def _open_as_saved(self, database):
        row = maintenance_gate._saved_row(database)
        reason = maintenance_gate.known_reason(row)
        if reason is None:
            raise _unfinished("the state of the writes")
        if reason == "restore":
            record = maintenance_gate.read_record(self.source)
            if not (maintenance_gate.fits(record, row) and record["root"] == str(self.paths.operations)):
                raise _unfinished("a restore")
        if maintenance_gate._claims(database):
            raise _unfinished("file changes")

    def _store(self, database):
        """What ``database``, a copy of the copy's own, is checked and opened with."""
        selection = effective_selection(self.folder / "config/extensions.json")
        return snapshot_database(Database(self.paths.database, assembly=host_assembly(ChangeFeed(), selection)), selection,
                                 database)

    def _entries(self):
        """``(path, kind, size)`` of all that is copied, by its path below the installation folder: folders before what they
        hold. Sockets and other special files are no content. A link is refused in a part that a backup saves, outside the
        work of expert sessions, as a backup refuses it."""
        for parent, folders, names in os.walk(self.folder, onerror=_failed_look):
            below = Path(parent).relative_to(self.folder)
            for name in sorted((*folders, *names)):
                path = (below / name).as_posix()
                info = os.lstat(self.folder / path)
                if stat.S_ISLNK(info.st_mode):
                    if not installation_parts._in_work(path) and any(
                            installation_parts._covers(part, path) for part in installation_parts.SAVED):
                        raise DomainError("invalid_backup", "The copy holds a link where Qorqbot has none: "
                                          + installation_parts.shown(path), details={"path": installation_parts.shown(path)})
                    yield path, "link", 0
                elif stat.S_ISDIR(info.st_mode):
                    yield path, "folder", 0
                elif stat.S_ISREG(info.st_mode):
                    yield path, "file", info.st_size

    def rebuild(self, prepare):
        """Copy everything into a new closed ``operations`` folder at its own path; what lies outside goes into its
        ``installation-parts``. Returns the rights of the folders as ``BackupStore.restore_in_place`` does."""
        # A disk without rights gives every file to everyone. Then, and after a copy that did not keep them, only the owner's
        # own rights are taken over.
        mask = 0o777 if not stat.S_IMODE(self.folder.stat().st_mode) & 0o077 else 0o700
        modes, copied = {}, []
        with _restore_staging(self.paths.operations) as staged:
            private_files.make_private_folders(staged / "installation-parts")
            for path, kind, _ in self._entries():
                source, target = self.folder / path, staged / installation_parts._below(path)
                if kind == "link":
                    private_files.make_link(private_files.read_link(source), target)
                    continue
                mode = private_files.mode_of(os.lstat(source), mask=mask)
                if kind == "folder":
                    if path != "operations":
                        private_files.make_private_folders(target)
                        modes[installation_parts._below(path).as_posix()] = mode
                    continue
                private_files.make_private_folders(target.parent)
                digest = hashlib.sha256()
                with source.open("rb") as content, os.fdopen(private_files.create_file(target.parent, target.name), "wb") as output:
                    for block in iter(lambda: content.read(1024 * 1024), b""):
                        digest.update(block)
                        output.write(block)
                private_files.set_private(target, mode=mode | 0o400)
                copied.append((source, target, digest.hexdigest()))
            for source, target, digest in copied:
                if _digest(source) != digest or _digest(target) != digest:
                    raise DomainError("storage_error", "A file of the copy was not the same when it was read twice: "
                                      + installation_parts.shown(source.relative_to(self.folder).as_posix()))
            self._close(staged)
            prepare(staged)
            os.sync()
        return {}, modes

    def _close(self, staged):
        """The database of the copy with its write-ahead file merged, checked and closed as by a restore."""
        database = staged / self.paths.database.relative_to(self.paths.operations)
        with closing(sqlite3.connect(database)) as connection:
            connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        private_files.remove_entry(staged / ".runtime", maintenance_gate.RECORD, missing_ok=True)
        saved = self._store(database)
        saved.validate_snapshot(database)
        opened = Database(database, assembly=saved.assembly, busy_timeout=saved.busy_timeout).open_existing()
        with closing(opened), opened.transaction() as uow:
            repository = uow.repository("maintenance_state")
            values, row = {"state": "closed", "message": maintenance_gate.REHEARSAL_MESSAGE}, repository.get("service")
            if row:
                repository.update("service", values, expected_revision=row["revision"])
            else:
                repository.insert({"id": "service", **values})
