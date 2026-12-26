"""Publish a verified, closed rehearsal without adopting another writer's entry."""

from contextlib import closing, contextmanager, nullcontext
import errno
import gc
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import stat
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import UUID

from qorqut.bootstrap.context_repository import provision_context_repository
from qorqut.composition.assembly import host_assembly
from qorqut.extensions import NO_EXTENSIONS
from qorqut.instance_paths import InstancePaths
from qorqut.service.changes import ChangeFeed
from qorqut.storage import recovery
from qorqut.storage.exports import snapshot_connection
from qorqut.storage.full_recovery import FullRecoveryStore
from qorqut_context import recovery as context
from qorqut_operations.contracts import DomainError
from qorqut_operations.storage.admission import InstallationRecoveryLock, RecoveryAdmission
from qorqut_operations.storage.database import Database
from qorqut_operations.storage.quiescence import KnownZeroWriters, QuiescenceProof, RecoveryQuiescer
from qorqut_system import private_files
from qorqut_system.errors import UnsupportedSystem

from installed_instance import add_installation


GENERATION = str(UUID(int=1))
AUTHORED = "files/notes.txt"
MARKER = ".runtime/restore-incomplete.json"
HELD = r"\Arestore-incomplete\.json\.held-[0-9a-f]{32}\Z"



class LocalTransport:
    """An unencrypted local stand-in for restic that copies the sealed generation into the private scratch folder."""

    def __init__(self, store):
        self.store = store

    def snapshots(self, generation):
        return [{"short_id": "fixture", "tags": ["qorqut-generation:" + generation]}]

    def verify(self):
        pass

    def restore(self, snapshot, raw):
        self.store._raw_path(raw, self.store.root).mkdir(parents=True)
        source = self.store._authority_source(GENERATION)
        shutil.copytree(source, self.store._raw_path(raw, source))


def entries(root):
    """Every entry below ``root`` with its identity and content digest; a folder's own times may move."""
    found = {}
    for path in sorted(root.rglob("*")):
        info = path.lstat()
        row = [info.st_ino, info.st_mode]
        if stat.S_ISREG(info.st_mode):
            row += [info.st_mtime_ns, info.st_size,
                    sha256(path.read_bytes()).hexdigest() if info.st_mode & stat.S_IRUSR else None]
        elif stat.S_ISLNK(info.st_mode):
            row.append(os.readlink(path))
        found[path.relative_to(root).as_posix()] = row
    return found


class BackupRestore(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Qorqbot makes an installation under its private mask, so the fixture does too, whatever the umask here.
        with private_files.private_umask():
            sandbox = tempfile.TemporaryDirectory()
            cls.addClassCleanup(sandbox.cleanup)
            cls.home = Path(sandbox.name).resolve()
            paths = InstancePaths(cls.home / "instance", {})
            paths.runtime.mkdir(mode=0o700, parents=True)
            paths.files.mkdir()
            (paths.operations / AUTHORED).write_bytes(b"saved")
            db = Database(paths.database, assembly=host_assembly(ChangeFeed())).initialize_target()
            cls.addClassCleanup(db.close)
            with db.transaction() as unit:
                unit.repository("principals").insert(dict(id=GENERATION, kind="human", display_name="Fixture", active=1))
            cls.commit = provision_context_repository(paths).revision
            add_installation(paths, db)
            cls.store = recovery.BackupStore(db, paths, extensions=NO_EXTENSIONS)
            lock = InstallationRecoveryLock(paths.locks / "recovery")
            # This synthetic installation has no services or terminals.
            host = SimpleNamespace(inventory_and_freeze=lambda timeout: QuiescenceProof("host", "frozen"),
                                   thaw=lambda: None)
            quiescer = RecoveryQuiescer(
                db, admission=RecoveryAdmission(installation_lock=lock), installation_lock=lock, host_writers=host,
                background=KnownZeroWriters("jobs"), signoffs=KnownZeroWriters("signoffs"),
                browser_writers=KnownZeroWriters("browser"))
            with quiescer.quiesce() as proof:
                cls.metadata = cls.store.create(GENERATION, barrier=proof)
            (paths.operations / AUTHORED).write_bytes(b"later edit")
            # Full recovery keeps its staged generations outside the operations root.
            cls.sealed = cls.home / "sealed"
            shutil.copytree(cls.store.destination / GENERATION, cls.sealed / GENERATION)

    def setUp(self):
        self.box = Path(self.enterContext(tempfile.TemporaryDirectory(dir=self.home)))
        self.target = self.box / "destination"

    def tearDown(self):
        self.assertEqual(list(self.box.glob(".restore-*")), [])

    def restore(self):
        return self.store.restore(GENERATION, self.target)

    def refuse(self):
        with self.assertRaises(DomainError) as raised:
            self.restore()
        self.assertEqual(raised.exception.code, "invalid_restore")

    def during_staging(self, event):
        mark = self.store.context.mark_incomplete

        def inject(stage, generation):
            marker = mark(stage, generation)
            event()
            return marker

        return patch.object(self.store.context, "mark_incomplete", inject)

    def compete(self):
        self.target.mkdir(exist_ok=True)
        (self.target / "files").mkdir()
        (self.target / AUTHORED).write_bytes(b"another writer")
        (self.target / "extra").write_bytes(b"also keep")
        self.competitor = self.target.stat()

    def check_competitor(self):
        self.assertTrue(os.path.samestat(self.target.stat(), self.competitor))
        self.assertEqual(self.target.stat().st_mode, self.competitor.st_mode)
        self.assertEqual((self.target / AUTHORED).read_bytes(), b"another writer")
        self.assertEqual((self.target / "extra").read_bytes(), b"also keep")
        self.assertFalse((self.target / MARKER).exists())

    def check_restored(self, result):
        self.assertEqual(result["state"], "closed")
        self.assertEqual(result["activation_root"], str(self.store.root))
        self.assertEqual((self.target / AUTHORED).read_bytes(), b"saved")
        self.assertEqual((self.store.root / AUTHORED).read_bytes(), b"later edit")
        database = self.target / self.store.database_relative
        if "scope" not in result:  # Only a full recovery result has a scope, and it names no database.
            self.assertEqual(result["database"], str(database))
        with closing(snapshot_connection(database)) as db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(db.execute("SELECT display_name FROM principals").fetchone()[0], "Fixture")
            self.assertEqual(db.execute("SELECT state FROM maintenance_state WHERE id='service'").fetchone()[0], "closed")
        self.assertEqual(result["context"]["status"], "restored")
        self.assertEqual(result["context"]["published_commit"], self.commit)
        self.assertEqual(result["context"]["manifest_sha256"], self.metadata["context"]["manifest_sha256"])
        self.assertFalse((self.target / MARKER).exists())

    def test_absent_and_existing_empty(self):
        for existing in (False, True):
            with self.subTest(existing=existing):
                self.target = self.box / str(existing)
                if existing:
                    self.target.mkdir()
                self.check_restored(self.restore())

    def test_windows_collision_and_sharing_simulation(self):
        rename = private_files.rename_entry_exclusive
        restore = Database.restore

        def track(db, *args, **kwargs):
            self.restored = restore(db, *args, **kwargs)
            return self.restored

        def windows(parent, source, target):
            if target != self.target.name:  # Only the publication collides. The one other move holds the marker.
                self.assertEqual(source, Path(MARKER).name)
                self.assertRegex(target, HELD)
                held.append(target)
                return rename(parent, source, target)
            self.assertTrue(self.restored._closed)
            if os.path.lexists(self.target):
                raise FileExistsError(errno.EEXIST, "Windows directory collision")
            attempts.append(source)
            if len(attempts) == 1:
                raise PermissionError(errno.EACCES, "sharing violation")
            rename(parent, source, target)

        for existing in (False, True):
            with self.subTest(existing=existing):
                self.target = self.box / str(existing)
                if existing:
                    self.target.mkdir()
                attempts, held = [], []
                with patch.object(Database, "restore", track), patch.object(private_files, "rename_entry_exclusive", windows):
                    self.check_restored(self.restore())
                self.assertEqual(len(attempts), 2)
                self.assertEqual(len(held), 1)

    def test_refuses_overlap_nonempty_and_non_directories(self):
        self.compete()
        self.refuse()
        self.check_competitor()
        root = self.store.root
        file = self.box / "file"
        file.write_bytes(b"keep")
        for path in (root, root.parent, root / "new", file, file / "new"):
            with self.subTest(path=path.name):
                self.target = path
                self.refuse()
        self.assertEqual(file.read_bytes(), b"keep")
        if hasattr(os, "mkfifo"):
            self.target = self.box / "fifo"
            os.mkfifo(self.target)
            self.refuse()
            self.assertTrue(stat.S_ISFIFO(self.target.stat().st_mode))

    def test_refuses_links_including_ancestors_and_dangling_links(self):
        folder = self.box / "empty"
        link = self.box / "link"
        try:
            link.symlink_to(folder, target_is_directory=True)
        except OSError as error:
            if getattr(error, "winerror", None) == 1314:
                self.skipTest("This account cannot create Windows symlinks")
            raise
        self.target = link
        self.refuse()
        folder.mkdir()
        self.refuse()
        self.target = link / "new"
        self.refuse()
        self.assertTrue(link.is_symlink())
        self.assertEqual(list(folder.iterdir()), [])

    def test_empty_destination_changed_during_staging(self):
        self.target.mkdir()
        moved = self.box / "original"

        def replace():
            self.target.rename(moved)
            self.target.mkdir()
            self.replacement = self.target.stat()

        with self.during_staging(replace):
            self.refuse()
        self.assertTrue(os.path.samestat(self.replacement, self.target.stat()))
        self.assertEqual(list(self.target.iterdir()), [])
        self.assertTrue(moved.is_dir())
        with self.during_staging(self.target.rmdir):
            self.refuse()
        self.assertFalse(self.target.exists())
        with self.during_staging(self.target.mkdir):
            self.refuse()
        self.assertEqual(list(self.target.iterdir()), [])

    def test_files_arrive_during_staging_or_empty_only_removal(self):
        self.target.mkdir()
        with self.during_staging(self.compete):
            self.refuse()
        self.check_competitor()
        self.target = self.box / "during-removal"
        self.target.mkdir()
        remove = private_files.remove_folder

        def populate(parent, name):
            self.compete()
            remove(parent, name)

        with patch.object(private_files, "remove_folder", populate):
            self.refuse()
        self.check_competitor()

    def test_new_files_at_publication_or_on_retry(self):
        rename = private_files.rename_entry_exclusive

        def compete(parent, source, name):
            attempts.append(source)
            if retry and len(attempts) == 1:
                raise PermissionError(errno.EACCES, "sharing violation")
            self.compete()
            rename(parent, source, name)

        for retry in (False, True):
            with self.subTest(retry=retry), patch.object(private_files, "rename_entry_exclusive", compete):
                attempts = []
                self.target = self.box / str(retry)
                self.refuse()
                self.assertEqual(len(attempts), 2 if retry else 1)
                self.check_competitor()

    def test_empty_directory_appears_at_exclusive_rename(self):
        rename = private_files.rename_entry_exclusive

        def compete(parent, source, name):
            self.target.mkdir()
            self.competitor = self.target.stat()
            rename(parent, source, name)

        with patch.object(private_files, "rename_entry_exclusive", compete):
            self.refuse()
        self.assertTrue(os.path.samestat(self.target.stat(), self.competitor))
        self.assertEqual(list(self.target.iterdir()), [])

    def test_io_failure_preserves_absence_and_original_owner_permissions(self):
        rename = private_files.rename_entry_exclusive

        def fail(parent, source, name, **kwargs):
            if "target_folder" in kwargs:  # Windows publishes a separate private empty folder.
                return rename(parent, source, name, **kwargs)
            self.assertFalse(os.path.lexists(self.target))
            raise original

        for mode in (None, 0o500, 0o750):
            with self.subTest(mode=mode), patch.object(private_files, "rename_entry_exclusive", fail):
                original = OSError(errno.EIO, "publication failed")
                self.target = self.box / str(mode)
                if mode is not None:
                    self.target.mkdir()
                    if os.name == "posix":
                        self.target.chmod(mode)
                with self.assertRaises(OSError) as raised:
                    self.restore()
                self.assertIs(raised.exception, original)
                if mode is None:
                    self.assertFalse(os.path.lexists(self.target))
                else:
                    self.assertEqual(list(self.target.iterdir()), [])
                    self.assertTrue(private_files.is_private(private_files.stat_folder(self.target)))
                    if os.name == "posix":
                        self.assertEqual(stat.S_IMODE(self.target.stat().st_mode) & ~mode, 0)

    def test_unrelated_io_failure_with_competing_files(self):
        self.target.mkdir()
        original = OSError(errno.EIO, "publication failed")

        def fail(*args):
            self.compete()
            raise original

        with patch.object(private_files, "rename_entry_exclusive", fail), self.assertRaises(OSError) as raised:
            self.restore()
        self.assertIs(raised.exception, original)
        self.check_competitor()

    def test_failed_retry_check_preserves_permission_error_and_competing_files(self):
        stat_entry = private_files.stat_entry

        def fail(parent, source, name):
            self.compete()
            raise original

        def check(parent, name):
            if publish.called and name == self.target.name:
                raise OSError(errno.EIO, "private stat details", str(self.target))
            return stat_entry(parent, name)

        for existing in (False, True):
            with self.subTest(existing=existing):
                self.target = self.box / str(existing)
                if existing:
                    self.target.mkdir()
                original = PermissionError(errno.EACCES, "publication denied")
                with (patch.object(private_files, "rename_entry_exclusive", side_effect=fail) as publish,
                      patch.object(private_files, "stat_entry", check),
                      self.assertRaises(PermissionError) as raised):
                    self.restore()
                self.assertIs(raised.exception, original)
                publish.assert_called_once()
                self.check_competitor()
                notes = " ".join(original.__notes__)
                self.assertIn("check the restore destination", notes)
                self.assertNotIn("private stat details", notes)
                self.assertNotIn(str(self.box), notes)

    def test_recreation_failure_is_reported_without_private_details(self):
        self.target.mkdir()
        original = OSError(errno.EIO, "publication failed")
        secondary = OSError(errno.ENOSPC, "private details", str(self.target))
        recreate = []

        def fail(*args):
            recreate.append(self.enterContext(patch.object(private_files, "make_folder", side_effect=secondary)))
            raise original

        with patch.object(private_files, "rename_entry_exclusive", fail), self.assertRaises(OSError) as raised:
            self.restore()
        self.assertIs(raised.exception, original)
        recreate[0].assert_called_once()
        self.assertFalse(os.path.lexists(self.target))
        note = " ".join(original.__notes__)
        self.assertIn("recreate", note)
        self.assertNotIn(str(self.box), note)
        self.assertNotIn("private details", note)

    def test_windows_private_recreation_simulation(self):
        rename = private_files.rename_entry_exclusive

        def fail_then_recreate(parent, source, name, **kwargs):
            attempts.append(source)
            if len(attempts) == 1:
                raise original
            self.assertTrue(private_files.is_private(private_files.stat_entry(parent, source)))
            self.assertEqual(list((self.box / attempts[0] / source).iterdir()), [])
            if race:
                self.compete()
            rename(parent, source, name, **kwargs)

        for race in (False, True):
            with self.subTest(race=race):
                attempts = []
                self.target = self.box / str(race)
                self.target.mkdir()
                original = OSError(errno.EIO, "publication failed")
                with (patch.object(recovery, "platform", SimpleNamespace(family=lambda: "windows")),
                      patch.object(private_files, "rename_entry_exclusive", fail_then_recreate),
                      self.assertRaises(OSError) as raised):
                    self.restore()
                self.assertIs(raised.exception, original)
                self.assertEqual(len(attempts), 2)
                if race:
                    self.check_competitor()
                    self.assertIn("recreate", " ".join(original.__notes__))
                else:
                    self.assertTrue(private_files.is_private(private_files.stat_folder(self.target)))
                    self.assertEqual(list(self.target.iterdir()), [])

    def test_context_interruption_preserves_published_data_marker_and_journal(self):
        marker = self.target / MARKER
        late = self.target / "late"

        def stop(restore, journal):
            self.assertEqual(journal["phase"], "runtime_installed")
            self.journal = restore.journal_path
            self.before = self.journal.read_bytes(), marker.read_bytes()
            late.write_bytes(b"keep")
            raise context.RecoveryError("restore_incomplete", "interrupted before repository")

        with patch.object(context._Restore, "_install_repository", stop), self.assertRaises(DomainError) as raised:
            self.restore()
        self.assertEqual(raised.exception.code, "restore_incomplete")
        self.assertEqual((self.journal.read_bytes(), marker.read_bytes()), self.before)
        self.assertEqual(json.loads(marker.read_bytes())["generation_id"], GENERATION)
        self.assertEqual(json.loads(self.journal.read_bytes())["phase"], "runtime_installed")
        self.assertEqual(late.read_bytes(), b"keep")
        self.assertEqual((self.target / AUTHORED).read_bytes(), b"saved")

    def stores(self):
        """Both callers of the Context adapter, each with its own new destination."""
        password = self.box / "unused-password"
        password.touch(mode=0o600)
        full = FullRecoveryStore(self.store.database, self.store.paths, extensions=NO_EXTENSIONS,
                                 repository=self.box / "unused-repository", password_file=password,
                                 authority_staging=self.sealed, restic=None)
        full.restic = LocalTransport(full)
        for store in (self.store, full):
            self.target = self.box / f"destination-{len(list(self.box.iterdir()))}"
            yield store

    def incomplete(self, store, expected=None):
        """The restore fails as incomplete, keeps every entry, stays closed and leaves no scratch or open file."""
        descriptors = Path("/proc/self/fd")
        gc.collect()  # Files the setup left open close here, not somewhere inside the restore.
        opened = len(list(descriptors.iterdir())) if descriptors.is_dir() else None
        with self.assertRaises(DomainError) as raised:
            store.restore(GENERATION, self.target)
        if opened is not None:
            self.assertEqual(len(list(descriptors.iterdir())), opened)
        self.assertEqual(raised.exception.code, "restore_incomplete")
        self.assertIsNotNone(raised.exception.__cause__)
        self.assertEqual(entries(self.target), self.kept if expected is None else expected())
        self.assertEqual((self.target / AUTHORED).read_bytes(), b"saved")
        with closing(snapshot_connection(self.target / self.store.database_relative)) as db:
            self.assertEqual(db.execute("SELECT state FROM maintenance_state WHERE id='service'").fetchone()[0], "closed")
        self.assertEqual([path for pattern in (".restore-*", ".full-recovery-*") for path in self.box.glob(pattern)], [])
        return raised.exception

    def after_context(self, event):
        """Run ``event`` once the Context pair has passed its final checks, before the marker is cleared."""
        finish = context._Restore._finish

        def finished(restore, journal, *, resumed):
            report = finish(restore, journal, resumed=resumed)
            self.assertEqual(json.loads(restore.journal_path.read_bytes())["phase"], "complete")
            event()
            self.kept = entries(self.target)
            return report

        return patch.object(context._Restore, "_finish", finished)

    def marker_changes(self):
        """Each way the entry at the marker's name can stop being the unchanged marker."""
        def aside():
            marker = self.target / MARKER
            return marker, Path(shutil.move(marker, self.target / "original-marker"))

        def identical():
            marker, original = aside()
            marker.write_bytes(original.read_bytes())

        def recreated():  # The system may give the new file the number of the removed one.
            marker = self.target / MARKER
            content, info = marker.read_bytes(), marker.stat()
            marker.unlink()
            marker.write_bytes(content)
            marker.chmod(stat.S_IMODE(info.st_mode))
            os.utime(marker, ns=(info.st_atime_ns, info.st_mtime_ns))

        def different():
            aside()[0].write_bytes(b"competing bytes")

        def rewritten(change=bytes.upper):
            marker = self.target / MARKER
            content, info = marker.read_bytes(), marker.stat()
            with marker.open("r+b") as stream:
                stream.write(change(content))
            os.utime(marker, ns=(info.st_atime_ns, info.st_mtime_ns))

        def folder():
            marker, _ = aside()
            marker.mkdir()
            (marker / "late").write_bytes(b"keep")

        changes = {"identical": identical, "recreated": recreated, "different": different, "rewritten": rewritten,
                   "rewritten with the same bytes": lambda: rewritten(bytes), "missing": aside, "folder": folder}
        if os.name == "posix":
            changes["link"] = lambda: Path.symlink_to(*aside())
            changes["hard link"] = lambda: os.link(self.target / MARKER, self.target / "second-name")
            changes["pipe"] = lambda: os.mkfifo(aside()[0])
            changes["unreadable"] = lambda: (self.target / MARKER).chmod(0)
        return changes

    def test_unchanged_marker_is_cleared_beside_a_late_file(self):
        for store in self.stores():
            with self.subTest(store=type(store).__name__):
                late = self.target / ".runtime/late"
                with self.after_context(lambda: late.write_bytes(b"keep")):
                    result = store.restore(GENERATION, self.target)
                del self.kept[MARKER]
                self.assertEqual(entries(self.target), self.kept)  # Before SQLite opens the copy and touches its files.
                self.check_restored(result)

    def test_marker_without_its_recorded_identity_is_kept_and_incomplete(self):
        for store in self.stores():
            restore = store.context.restore

            def unidentified(*args, original, **kwargs):
                return restore(*args, **kwargs)

            with (self.subTest(store=type(store).__name__), self.after_context(lambda: None),
                  patch.object(store.context, "restore", unidentified)):
                self.incomplete(store)
                self.assertTrue((self.target / MARKER).is_file())

    def test_changed_marker_is_kept_and_incomplete_after_the_context_checks(self):
        for name, change in self.marker_changes().items():
            for store in self.stores():
                with self.subTest(change=name, store=type(store).__name__), self.after_context(change):
                    self.incomplete(store)

    def test_marker_changed_at_publication_is_kept_and_incomplete(self):
        for name in ("identical", "recreated", "rewritten", "missing"):
            change = self.marker_changes()[name]
            for store in self.stores():
                restore = store.context.restore

                def published(*args, **kwargs):
                    change()
                    return restore(*args, **kwargs)

                with (self.subTest(change=name, store=type(store).__name__), self.after_context(lambda: None),
                      patch.object(store.context, "restore", published)):
                    self.incomplete(store)

    def test_failed_check_or_removal_keeps_the_marker_and_the_first_cause(self):
        close = os.close
        for operation in ("open_read", "changed_at", "remove_entry"):
            for store in self.stores():
                failure = OSError(errno.EIO, "injected")
                real = getattr(private_files, operation)
                reached = []

                def fail(*args, **kwargs):
                    if not reached:
                        return real(*args, **kwargs)
                    reached.append(operation)
                    raise failure

                def closing_fails(descriptor):
                    close(descriptor)
                    if len(reached) == 2 and operation == "changed_at":  # Its descriptor is open when it fails.
                        reached.append("close")
                        raise OSError(errno.EIO, "later failure")

                with (self.subTest(operation=operation, store=type(store).__name__),
                      self.after_context(lambda: reached.append("cleanup")),
                      patch.object(private_files, operation, fail), patch.object(os, "close", closing_fails)):
                    self.assertIs(self.incomplete(store).__cause__, failure)
                    self.assertEqual(reached[1:], [operation] + ["close"] * (operation == "changed_at"))

    def moves(self, *, before=lambda: None, held=lambda: None, back=None):
        """Run ``before`` just before the checked marker is moved aside, ``held`` while it is held, and fail the move
        back with ``back``."""
        rename = private_files.rename_entry_exclusive
        name = Path(MARKER).name
        self.held = None

        def move(folder, source, target, **kwargs):
            if source == name:
                self.assertRegex(target, HELD)
                self.held = target
                before()
                self.kept = entries(self.target)
                rename(folder, source, target, **kwargs)
                held()
            elif target == name and back is not None:
                raise back
            else:
                rename(folder, source, target, **kwargs)

        return patch.object(private_files, "rename_entry_exclusive", move)

    def held_entry(self):
        """The entries kept when the moved one could not be moved back."""
        return {f".runtime/{self.held}" + name.removeprefix(MARKER) if name == MARKER or name.startswith(MARKER + "/")
                else name: row for name, row in self.kept.items()}

    def check_held_error(self, error):
        self.assertIn(self.held, error.message)
        self.assertEqual(error.details["held"], self.held)

    def test_entry_arriving_after_the_first_check_is_moved_back(self):
        for name in ("identical", "different", "missing", "folder"):
            for store in self.stores():
                with (self.subTest(change=name, store=type(store).__name__),
                      self.moves(before=self.marker_changes()[name])):
                    self.incomplete(store)

    def test_marker_name_taken_before_the_move_back_keeps_both_entries(self):
        for change in (lambda: None, self.marker_changes()["different"]):
            for store in self.stores():
                arrived = {}

                def compete():
                    (self.target / MARKER).write_bytes(b"last writer")
                    arrived[MARKER] = entries(self.target)[MARKER]

                with self.subTest(store=type(store).__name__), self.moves(before=change, held=compete):
                    error = self.incomplete(store, lambda: self.held_entry() | arrived)
                    self.check_held_error(error)
                    self.assertEqual((self.target / MARKER).read_bytes(), b"last writer")

    def test_failed_move_back_names_the_held_entry_and_keeps_the_first_cause(self):
        for name in ("different", "folder"):
            for store in self.stores():
                with (self.subTest(change=name, store=type(store).__name__),
                      self.moves(before=self.marker_changes()[name], back=OSError(errno.EIO, "later failure"))):
                    error = self.incomplete(store, self.held_entry)
                    self.check_held_error(error)
                    self.assertNotIn("later failure", str(error.__cause__))
                    self.assertFalse(os.path.lexists(self.target / MARKER))

    def test_unfinished_second_check_moves_the_marker_back(self):
        for store in self.stores():
            failure = OSError(errno.EIO, "unreadable")
            read = private_files.open_read

            def unreadable(folder, name, **kwargs):
                if name == self.held:
                    raise failure
                return read(folder, name, **kwargs)

            with (self.subTest(store=type(store).__name__), self.moves(),
                  patch.object(private_files, "open_read", unreadable)):
                self.assertIs(self.incomplete(store).__cause__, failure)

    def test_interruption_while_held_moves_the_marker_back_or_names_the_held_file(self):
        def interrupt():
            raise KeyboardInterrupt

        for back in (None, OSError(errno.EIO, "later failure")):
            for store in self.stores():
                remove = private_files.remove_entry

                def stopped(folder, name, **kwargs):
                    if name == self.held:
                        interrupt()
                    return remove(folder, name, **kwargs)

                with (self.subTest(back=back, store=type(store).__name__), self.moves(back=back),
                      patch.object(private_files, "remove_entry", stopped), self.assertRaises(KeyboardInterrupt) as raised):
                    store.restore(GENERATION, self.target)
                self.assertEqual(entries(self.target), self.kept if back is None else self.held_entry())
                if back is not None:
                    self.assertIn(self.held, " ".join(raised.exception.__notes__))

    @unittest.skipUnless(hasattr(os, "fork"), "stops a forked process")
    def test_process_stopped_while_held_leaves_a_recognisable_file(self):
        for store in self.stores():
            with self.subTest(store=type(store).__name__):
                child = os.fork()
                if not child:
                    try:
                        with self.moves(held=lambda: os._exit(23)):
                            store.restore(GENERATION, self.target)
                    finally:
                        os._exit(1)
                self.assertEqual(os.waitstatus_to_exitcode(os.waitpid(child, 0)[1]), 23)
                self.assertFalse(os.path.lexists(self.target / MARKER))
                held, = (self.target / MARKER).parent.glob(Path(MARKER).name + ".held-*")
                self.assertEqual(json.loads(held.read_bytes())["generation_id"], GENERATION)
                with closing(snapshot_connection(self.target / self.store.database_relative)) as db:
                    state = db.execute("SELECT state FROM maintenance_state WHERE id='service'").fetchone()[0]
                self.assertEqual(state, "closed")

    def test_marker_is_left_in_place_when_it_cannot_be_moved_exclusively(self):
        rename, remove = private_files.rename_entry_exclusive, private_files.remove_entry
        name = Path(MARKER).name
        for failure in (UnsupportedSystem("no exclusive rename"), OSError(errno.EINVAL, "no exclusive rename"),
                        FileExistsError(errno.EEXIST, "held name taken")):
            def refuse(folder, source, target, **kwargs):
                if source == name:
                    raise failure
                return rename(folder, source, target, **kwargs)

            def only_others(folder, entry, **kwargs):
                self.assertFalse(entry.startswith(name))
                return remove(folder, entry, **kwargs)

            for store in self.stores():
                with (self.subTest(failure=type(failure).__name__, store=type(store).__name__),
                      self.after_context(lambda: None), patch.object(private_files, "rename_entry_exclusive", refuse),
                      patch.object(private_files, "remove_entry", only_others)):
                    self.assertIs(self.incomplete(store).__cause__, failure)

    def restore_authority(self, *, in_transaction=None, on_close=None, wrong_counts=False):
        """Run the full store's authority restore with the given failures; returns its error, if any, once it has been
        checked that the restored database was closed, without waiting for a collection."""
        _, store = self.stores()
        stage = self.box / f"stage-{len(list(self.box.iterdir()))}"
        restore, validate, databases = Database.restore, Database.validate_snapshot, []

        def restored(database, *args, **kwargs):
            opened = restore(database, *args, **kwargs)
            databases.append(opened)
            transaction, close = opened.transaction, opened.close

            @contextmanager
            def failing():
                with transaction():
                    raise in_transaction
                yield

            def closed():
                close()
                if on_close is not None:
                    raise on_close

            if in_transaction is not None:
                self.enterContext(patch.object(opened, "transaction", failing))
            self.enterContext(patch.object(opened, "close", closed))
            return opened

        def counted(database, path):
            found = validate(database, path)
            if databases and Path(path) == databases[0].path:
                self.assertTrue(databases[0]._closed)
                if wrong_counts:
                    found["record_counts"]["principals"] += 1
            return found

        error = None
        with patch.object(Database, "restore", restored), patch.object(Database, "validate_snapshot", counted):
            try:
                store._restore_authority(self.sealed / GENERATION, GENERATION, stage)
            except DomainError as raised:
                error = raised
        database, = databases
        self.assertTrue(database._closed)
        self.assertEqual(len(database._pool), 0)
        return error

    def test_full_restore_closes_the_restored_database(self):
        self.assertIsNone(self.restore_authority())

    def test_full_restore_closes_the_restored_database_after_a_failure(self):
        failure = OSError(errno.EIO, "inside the transaction")
        error = self.restore_authority(in_transaction=failure)
        self.assertEqual(error.code, "invalid_restore")
        self.assertIs(error.__cause__, failure)
        error = self.restore_authority(wrong_counts=True)
        self.assertEqual(error.code, "invalid_restore")
        self.assertIsInstance(error.__cause__, ValueError)

    def test_full_restore_reports_a_failed_close_without_hiding_an_earlier_error(self):
        failure, later = OSError(errno.EIO, "inside the transaction"), OSError(errno.EIO, "while closing")
        error = self.restore_authority(in_transaction=failure, on_close=later)
        self.assertEqual(error.code, "invalid_restore")
        self.assertIs(error.__cause__, failure)
        self.assertIn("could not be closed", " ".join(failure.__notes__))
        error = self.restore_authority(on_close=later)
        self.assertEqual(error.code, "invalid_restore")
        self.assertIs(error.__cause__, later)

    def test_runtime_merge_neither_replaces_nor_changes_the_marker(self):
        _, store = self.stores()
        transport, merge = store.restic.restore, store._merge_runtime
        old = b'{"generation_id":"an earlier restore"}'
        seen = []

        def captured(snapshot, raw):
            transport(snapshot, raw)
            root = store._raw_path(raw, store.root)
            for name, content in ((MARKER, old), (".runtime/other", b"not merged"), (".git/fixture", b"merged")):
                (root / name).parent.mkdir(exist_ok=True)
                (root / name).write_bytes(content)

        def merged(raw, stage, authority):
            before = store.context.marker_identity(stage / MARKER)
            merge(raw, stage, authority)
            seen.append((before, store.context.marker_identity(stage / MARKER)))
            self.assertEqual((raw / MARKER).read_bytes(), old)

        with patch.object(store.restic, "restore", captured), patch.object(store, "_merge_runtime", merged):
            self.check_restored(store.restore(GENERATION, self.target))
        (before, after), = seen
        self.assertEqual(before, after)
        self.assertEqual(json.loads(after.content)["generation_id"], GENERATION)
        self.assertEqual((self.target / ".git/fixture").read_bytes(), b"merged")
        self.assertFalse((self.target / ".runtime/other").exists())

    def test_unidentified_staged_marker_is_refused_before_publication(self):
        for store in self.stores():
            mark = store.context.mark_incomplete

            def lost(stage, generation):
                marker = mark(stage, generation)
                marker.unlink()
                return marker

            with (self.subTest(store=type(store).__name__), patch.object(store.context, "mark_incomplete", lost),
                  self.assertRaises(DomainError) as raised):
                store.restore(GENERATION, self.target)
            self.assertEqual(raised.exception.code, "invalid_restore")
            self.assertFalse(os.path.lexists(self.target))

    @contextmanager
    def full_restore(self, original, *, existing=None):
        """Yield one full recovery store, its destination and its restore call; ``existing`` makes an empty folder.

        ``original`` selects the original-root restore, for which the synthetic root is retired and then put back.
        """
        if original and os.name != "posix":
            self.skipTest("Renames the synthetic root while its database is open")
        _, store = self.stores()
        target = store.root if original else self.target
        retired = self.box / "retired-root"
        if original:
            target.rename(retired)
        try:
            if existing is not None:
                target.mkdir()
                if os.name == "posix":
                    target.chmod(existing)
            if original:
                yield store, target, lambda: store.restore_original_root(GENERATION, quiescence=nullcontext())
            else:
                yield store, target, lambda: store.restore(GENERATION, target)
        finally:
            if original:
                if target.is_dir():
                    shutil.rmtree(target)
                else:
                    target.unlink(missing_ok=True)
                retired.rename(target)

    @contextmanager
    def at_publication(self, target, event, *, removal=False):
        """Run ``event`` once, just before the staged root is renamed to ``target``, or with ``removal`` just before
        the empty folder there is removed. Yields what was at ``target`` then: nothing, or the folder's entries."""
        rename, exclusive, rmdir = os.rename, private_files.rename_entry_exclusive, os.rmdir
        found = []

        def fire():
            if not found:
                found.append(sorted(os.listdir(target)) if os.path.lexists(target) else None)
                event()

        def plain(source, destination, *args, **kwargs):
            if not removal and Path(source).name == "rehearsal-root" and Path(destination) == target:
                fire()
            return rename(source, destination, *args, **kwargs)

        def atomic(folder, source, name, **kwargs):
            if not removal and source == "rehearsal-root" and name == target.name:
                fire()
            return exclusive(folder, source, name, **kwargs)

        def remove(entry, *args, **kwargs):
            if removal and Path(entry) in (target, Path(target.name)):
                fire()
            return rmdir(entry, *args, **kwargs)

        with (patch.object(os, "rename", plain), patch.object(private_files, "rename_entry_exclusive", atomic),
              patch.object(os, "rmdir", remove)):
            yield found

    def no_scratch(self, target):
        self.assertEqual([path for pattern in (".restore-*", ".full-recovery-*") for path in target.parent.glob(pattern)],
                         [])

    def entry(self, path):
        """The entry's identity and everything it holds."""
        info = path.lstat()
        return info.st_ino, info.st_mode, entries(path) if stat.S_ISDIR(info.st_mode) else path.read_bytes()

    def keeps_competitor(self, original, arrive, *, existing=None, removal=False):
        with self.full_restore(original, existing=existing) as (_, target, restore):
            planted = []

            def event():
                arrive(target)
                planted.append(self.entry(target))

            with self.at_publication(target, event, removal=removal) as found, self.assertRaises(Exception) as raised:
                restore()
            self.assertEqual(found, [[] if removal else None])
            self.assertEqual([self.entry(target)], planted)
            self.assertIsInstance(raised.exception, DomainError)
            self.assertEqual(raised.exception.code, "invalid_restore")
            self.no_scratch(target)

    def test_full_restores_publish_to_an_absent_or_empty_destination(self):
        for original in (False, True):
            for existing in (None, 0o750):
                with (self.subTest(original=original, existing=existing),
                      self.full_restore(original, existing=existing) as (_, target, restore)):
                    with self.at_publication(target, lambda: None) as found:
                        result = restore()
                    self.assertEqual(found, [None])
                    self.assertEqual((result["state"], result["destination"]), ("closed", str(target)))
                    self.assertEqual(result["context"]["status"], "restored")
                    self.assertEqual((target / AUTHORED).read_bytes(), b"saved")
                    self.assertFalse((target / MARKER).exists())
                    self.no_scratch(target)

    def test_full_restores_keep_an_entry_that_arrives_at_publication(self):
        def populated(target):
            target.mkdir()
            (target / "late").write_bytes(b"keep")

        arrivals = {"empty folder": Path.mkdir, "populated folder": populated,
                    "file": lambda target: target.write_bytes(b"keep")}
        for original in (False, True):
            for name, arrive in arrivals.items():
                with self.subTest(original=original, arrival=name):
                    self.keeps_competitor(original, arrive)

    def test_full_restores_keep_a_file_that_arrives_before_the_empty_folder_is_removed(self):
        for original in (False, True):
            with self.subTest(original=original):
                self.keeps_competitor(original, lambda target: (target / "late").write_bytes(b"keep"),
                                      existing=0o750, removal=True)

    def test_full_restores_refuse_an_empty_folder_swapped_in_during_staging(self):
        for original in (False, True):
            with (self.subTest(original=original),
                  self.full_restore(original, existing=0o750) as (store, target, restore)):
                mark, swapped = store.context.mark_incomplete, []
                moved = self.box / f"moved-{original}"

                def swap(stage, generation):
                    marker = mark(stage, generation)
                    target.rename(moved)
                    target.mkdir()
                    swapped.append(self.entry(target))
                    return marker

                with patch.object(store.context, "mark_incomplete", swap), self.assertRaises(DomainError) as raised:
                    restore()
                self.assertEqual(raised.exception.code, "invalid_restore")
                self.assertEqual([self.entry(target)], swapped)
                self.assertTrue(moved.is_dir())
                self.no_scratch(target)

    def failed_publication(self, original, existing):
        failure = OSError(errno.EIO, "publication failed")

        def fail():
            raise failure

        with self.full_restore(original, existing=existing) as (_, target, restore):
            with self.at_publication(target, fail) as found, self.assertRaises(OSError) as raised:
                restore()
            self.assertEqual(found, [None])
            self.assertIs(raised.exception, failure)
            if existing is None:
                self.assertFalse(os.path.lexists(target))
            else:
                self.assertTrue(target.is_dir())
                self.assertEqual(list(target.iterdir()), [])
                self.assertTrue(private_files.is_private(private_files.stat_folder(target)))
                if os.name == "posix":
                    self.assertEqual(stat.S_IMODE(target.stat().st_mode) & ~existing, 0)
            self.no_scratch(target)

    def test_full_restores_put_the_empty_folder_back_after_a_failed_publication(self):
        for original in (False, True):
            for existing in (None, 0o500, 0o750):
                with self.subTest(original=original, existing=existing):
                    self.failed_publication(original, existing)

    def test_full_windows_private_recreation_simulation(self):
        for original in (False, True):
            with (self.subTest(original=original),
                  patch.object(recovery, "platform", SimpleNamespace(family=lambda: "windows"))):
                self.failed_publication(original, 0o750)

    def test_same_capture_resume_clears_only_the_original_marker(self):
        restore = self.store.context.restore

        def stop(*args):
            raise context.RecoveryError("restore_incomplete", "interrupted before repository")

        for changed in (False, True):
            with self.subTest(changed=changed):
                self.target = self.box / str(changed)
                with (patch.object(context._Restore, "_install_repository", stop),
                      patch.object(self.store.context, "restore", side_effect=restore) as called,
                      self.assertRaises(DomainError)):
                    self.restore()
                if changed:
                    self.marker_changes()["identical"]()
                    before = entries(self.target)[MARKER]
                    for _ in range(2):
                        with self.assertRaises(DomainError) as raised:
                            restore(*called.call_args.args, **called.call_args.kwargs)
                        self.assertEqual(raised.exception.code, "restore_incomplete")
                        self.assertEqual(entries(self.target)[MARKER], before)
                else:
                    self.assertEqual(restore(*called.call_args.args, **called.call_args.kwargs)["status"], "restored")
                    self.assertFalse((self.target / MARKER).exists())
