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
from .recovery import _restore_staging, _verification_copy, authored_inventory, close_gate, snapshot_database


def _unfinished(sign):
    return DomainError("invalid_backup", "The copy was made while Qorqbot ran, or while an update, a backup or a restore was not "
                       "finished. It cannot be restored. Use another copy or a backup.", details={"sign": sign})


def _merge_journal(database):
    with closing(sqlite3.connect(database)) as connection:
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")


class PlainCopy:
    """Only read, and without digests to check it against: what counts is what it says about itself."""

    noun = "copy"

    def __init__(self, paths, folder):
        folder = Path(os.path.realpath(folder))
        whole = (folder / "instance/operations").is_dir()
        self.paths, self.folder, self.package = paths, folder / "instance" if whole else folder, folder if whole else None
        if not (self.folder / "operations").is_dir():
            raise DomainError("not_found", f"There is no copy of a Qorqbot folder at {folder}")
        home = paths.instance_root
        if home.is_relative_to(self.folder) or self.folder.is_relative_to(home):
            raise DomainError("invalid_restore", "The copy must lie outside the installation's own folder")
        try:
            self.source = InstancePaths(self.folder, {})
        except InstancePathError as error:
            raise DomainError("invalid_backup", f"The copy cannot be read: {error}") from error

    def check(self, require_release):
        """``require_release(version)`` refuses another release."""
        installation_parts.require_needed(self.source)
        if self.package is not None:
            from qorqut.owner_settings import _payload_version
            require_release(_payload_version(self.package))
        root = json.loads((self.folder / "config/agentic-layer.json").read_text(encoding="utf-8")).get("root")
        if root != str(self.paths.agentic_root):
            original = str(Path(str(root)).parent.parent)
            raise DomainError("restore_other_root", f"This copy belongs to the folder {original}. It can only be restored there.",
                              details={"original": original})
        self._require_finished()
        self.date = datetime.fromtimestamp(self.source.database.stat().st_mtime, UTC).date().isoformat()
        changed = []  # such documents are named and come back as they are: the copy may be all that is left
        with private_files.temporary_folder(prefix="qorqut-restore-check-") as folder:
            database = _verification_copy(self.source.database, _digest(self.source.database), Path(folder))
            _merge_journal(database)
            self._store(database).validate_snapshot(database)
            self._require_settled(database)
            authored_inventory(database, self.source, skip_external_workers=True, original=self.paths.operations, changed=changed)
        self.bytes = sum(info.st_size for _, info in self._entries() if stat.S_ISREG(info.st_mode))
        return {"complete": True, "created_at": self.date, "contents": {}, "left_out": [], "not_recognised": [], "not_saved": [],
                "working": [], "changed_documents": changed}

    def _require_finished(self):
        if sign := maintenance_gate.unfinished_restore(self.source):
            raise _unfinished(sign)
        try:
            require_complete(self.source)
        except DomainError as error:
            raise _unfinished("config/extension-install.json") from error
        for path in (change_path(self.source), self.folder / "config/.agentic-layer.pending"):
            if os.path.lexists(path):
                raise _unfinished(path.relative_to(self.folder).as_posix())

    def _require_settled(self, database):
        row = maintenance_gate._saved_row(database)
        reason = maintenance_gate.known_reason(row)
        if reason is None:
            raise _unfinished("the state of the writes")
        if reason == "restore":
            record = maintenance_gate.read_record(self.source)
            if not maintenance_gate.fits(record, row) or record["root"] != str(self.paths.operations):
                raise _unfinished("a restore")
        if maintenance_gate._claims(database):
            raise _unfinished("file changes")

    def _store(self, database):
        selection = effective_selection(self.folder / "config/extensions.json")
        here = Database(self.paths.database, assembly=host_assembly(ChangeFeed(), selection))
        return snapshot_database(here, selection, database)

    def _entries(self):
        """``(path below the installation folder, lstat)``, a folder before what it holds. Sockets and the like are left out."""
        def fail(error):
            raise error

        for parent, folders, names in os.walk(self.folder, onerror=fail):
            for name in sorted(folders + names):
                path, info = Path(parent, name).relative_to(self.folder).as_posix(), os.lstat(os.path.join(parent, name))
                if stat.S_ISLNK(info.st_mode):
                    if not installation_parts._in_work(path) and any(
                            installation_parts._covers(part, path) for part in installation_parts.SAVED):
                        shown = installation_parts.shown(path)
                        raise DomainError("invalid_backup", "The copy holds a link where Qorqbot has none: " + shown,
                                          details={"path": shown})
                elif not stat.S_ISDIR(info.st_mode) and not stat.S_ISREG(info.st_mode):
                    continue
                yield path, info

    def rebuild(self, prepare):
        """Returns as ``BackupStore.restore_in_place`` does."""
        # From a copy whose folder others can read, as on a disk without rights, only the owner's own rights are taken over.
        mask = 0o700 if stat.S_IMODE(self.folder.stat().st_mode) & 0o077 else 0o777
        modes, copied = {}, []
        with _restore_staging(self.paths.operations) as staged:
            private_files.make_private_folders(staged / "installation-parts")
            for path, info in self._entries():
                below = installation_parts._below(path)
                source, target = self.folder / path, staged / below
                if stat.S_ISLNK(info.st_mode):
                    private_files.make_link(private_files.read_link(source), target)
                elif stat.S_ISDIR(info.st_mode):
                    if path != "operations":
                        private_files.make_private_folders(target)
                        modes[below.as_posix()] = private_files.mode_of(info, mask=mask)
                else:
                    private_files.make_private_folders(target.parent)
                    digest = hashlib.sha256()
                    with (source.open("rb") as content,
                          os.fdopen(private_files.create_file(target.parent, target.name), "wb") as output):
                        while block := content.read(1024 * 1024):
                            digest.update(block)
                            output.write(block)
                    private_files.set_private(target, mode=private_files.mode_of(info, mask=mask) | 0o400)
                    copied.append((path, target, digest.hexdigest()))
            for path, target, digest in copied:
                if _digest(self.folder / path) != digest or _digest(target) != digest:
                    raise DomainError("storage_error", "A file of the copy was not the same when it was read twice: "
                                      + installation_parts.shown(path))
            self._close(staged)
            prepare(staged)
            os.sync()
        return {}, modes

    def _close(self, staged):
        database = staged / self.paths.database.relative_to(self.paths.operations)
        _merge_journal(database)
        private_files.remove_entry(staged / ".runtime", maintenance_gate.RECORD, missing_ok=True)
        saved = self._store(database)
        saved.validate_snapshot(database)
        close_gate(Database(database, assembly=saved.assembly, busy_timeout=saved.busy_timeout).open_existing(),
                   maintenance_gate.REHEARSAL_MESSAGE)
