"""Nothing in a backup or a restored installation is more open than in the original (Linux and macOS rights)."""
from contextlib import closing, contextmanager, nullcontext
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import threading
import unittest
from unittest import mock

from qorqut.agentic import provisioning
from qorqut.extensions import NO_EXTENSIONS
from qorqut.storage import installation_parts, recovery
from qorqut_context.engine import Context, file_lock, initialization_problem
from qorqut_operations.contracts import DomainError, canonical_bytes
from qorqut_system import private_files
from qorqut_system.errors import PrivateFileError

from installed_instance import quiesced, write_format_2
from test_installation_parts import FILES, SESSION, Full, build, open_database, uid, write

MASKS = (0o022, 0o002)
# Folders below the installation folder that keep rights of their own: authored ones and ones of a saved part.
RECORDED = {
    "operations/files/open": 0o755,
    "operations/files/closed": 0o500,
    "operations/files/private": 0o700,
    SESSION + "repo": 0o755,
    SESSION + "repo/shut": 0o500,
}


@contextmanager
def umask(mode):
    previous = os.umask(mode)
    try:
        yield
    finally:
        os.umask(previous)


def current_umask():
    value = os.umask(0o077)
    os.umask(value)
    return value


def entries(root):
    """``(path below root, mode)`` of ``root`` and of every folder and file below it; links are not followed."""
    yield Path("."), stat.S_IMODE(root.lstat().st_mode)
    for folder, folders, files in os.walk(root):
        for name in (*folders, *files):
            path = Path(folder) / name
            info = path.lstat()
            if not stat.S_ISLNK(info.st_mode):
                yield path.relative_to(root), stat.S_IMODE(info.st_mode)


@unittest.skipIf(os.name == "nt" or os.geteuid() == 0, "needs rights bits that hold for their owner")
class Rights(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        sandbox = tempfile.TemporaryDirectory()
        cls.addClassCleanup(sandbox.cleanup)
        cls.home = Path(sandbox.name).resolve()
        with umask(0o077):
            cls.paths = build(cls.home)
            root = cls.paths.instance_root
            for name in RECORDED:
                write(root, name + "/kept.txt", b"kept")
            write(root, "operations/projects/alpha/code/package/module.py", b"# code\n")
            subprocess.run(["git", "-C", str(root / "operations/projects/alpha"), "init", "-q"], check=True)
            # As ``initialize`` leaves a new installation: owner-only throughout.
            for path in (root, *root.rglob("*")):
                if not path.is_symlink():
                    private_files.set_private(path, mode=stat.S_IMODE(path.lstat().st_mode) & ~0o077)
        (root / "operations/projects/alpha/code").chmod(0o755)
        for name, mode in sorted(RECORDED.items(), reverse=True):
            (root / name).chmod(mode)
        cls.db = open_database(cls.paths)
        cls.addClassCleanup(cls.db.close)

    def setUp(self):
        self.box = Path(self.enterContext(tempfile.TemporaryDirectory(dir=self.home)))

    def store(self, destination):
        return recovery.BackupStore(self.db, self.paths, destination, extensions=NO_EXTENSIONS)

    def backup(self, store, number):
        return quiesced(self.db, self.paths, lambda proof: store.create(uid(number), barrier=proof))

    def original(self, restored):
        """The path in the installation of what is at ``restored`` below a restored root."""
        parts = restored.parts
        if parts[:1] == ("installation-parts",):
            return self.paths.instance_root.joinpath(*parts[1:]) if parts[1:] else None
        return self.paths.operations.joinpath(*parts)

    def more_open(self, root, original=lambda path: None):
        """What has a right that its original lacks; without an original, any right of others."""
        found = []
        for path, mode in entries(root):
            source = original(path)
            allowed = (stat.S_IMODE(source.lstat().st_mode) if source is not None and os.path.lexists(source)
                       else 0o700)
            if mode & ~allowed:
                found.append(f"{path.as_posix()} {mode:04o} (at most {allowed:04o})")
        return sorted(found)

    def assert_private_above(self, path):
        """The folders that were made on the way to ``path``, below this test's own folder."""
        made = [folder for folder in (path, *path.parents) if self.box in folder.parents]
        self.assertEqual({str(folder): oct(stat.S_IMODE(folder.lstat().st_mode)) for folder in made},
                         {str(folder): "0o700" for folder in made})

    def assert_restored(self, destination, *, recorded=True):
        self.assertEqual(self.more_open(destination, self.original), [])
        for name, mode in RECORDED.items():
            parts = Path(name).parts
            path = destination.joinpath(*parts[1:])
            self.assertEqual(oct(stat.S_IMODE(path.lstat().st_mode)), oct(mode if recorded else 0o700), name)
            self.assertEqual((path / "kept.txt").read_bytes(), b"kept", name)

    def test_a_backup_and_its_restore_under_an_open_umask(self):
        for number, mask in enumerate(MASKS, 20):
            with self.subTest(umask=oct(mask)), umask(mask):
                backups = self.box / f"{number}/on/the/way/backups"
                destination = self.box / f"{number}/also/on/the/way/rehearsal"
                store = self.store(backups)
                self.backup(store, number)
                self.assertEqual(self.more_open(backups), [])
                self.assert_private_above(backups)

                result = store.restore(uid(number), destination)

                self.assertEqual(result.get("kept_private"), [])
                self.assertEqual(current_umask(), mask)
                self.assert_restored(destination)
                self.assert_private_above(destination.parent)

    def test_a_full_backup_and_its_restore_under_an_open_umask(self):
        for number, mask in enumerate(MASKS, 30):
            with self.subTest(umask=oct(mask)), umask(mask):
                box = self.box / str(number)
                box.mkdir(mode=0o700)
                with mock.patch.object(self, "box", box):
                    store = Full.full(self)
                taken = {}

                def keep(paths, generation, timestamp, *, excludes, backup=store.restic.backup):
                    taken["open"] = self.more_open(store.authority_staging)
                    # Stand-in: restic keeps what it is given. The folders that the stand-in makes itself are private.
                    with umask(0o077):
                        backup(paths, generation, timestamp, excludes=excludes)

                with mock.patch.object(store.restic, "backup", keep):
                    quiesced(self.db, self.paths, lambda proof: store.create(uid(number), quiescence=nullcontext(proof)))
                self.assertEqual(taken["open"], [])
                for made in (store.repository, store.authority_staging):
                    if made.exists():
                        self.assertEqual(self.more_open(made), [])
                destination = box / "also/on/the/way/rehearsal"

                result = store.restore(uid(number), destination)

                self.assertEqual(result.get("kept_private"), [])
                self.assertEqual(current_umask(), mask)
                self.assert_restored(destination)
                self.assert_private_above(destination.parent)
                code = destination / "projects/alpha/code"
                self.assertEqual(stat.S_IMODE(code.lstat().st_mode), 0o755)  # as restic keeps it

    def test_the_unlisted_parent_of_the_overseer_archive_is_private(self):
        # Only the archive is a saved part: the folder above it is in no list, and the product refuses it open.
        store = self.store(self.box / "backups")
        self.backup(store, 70)
        for mask in MASKS:
            with self.subTest(umask=oct(mask)), umask(mask):
                destination = self.box / f"{mask:o}/rehearsal"
                store.restore(uid(70), destination)
                runtime = destination / ".runtime"
                self.assertEqual(oct(stat.S_IMODE((runtime / "overseer").lstat().st_mode)), "0o700")
                for folder in (runtime / "overseer", runtime / "overseer/archive"):
                    self.assertEqual(provisioning.inspect(folder, runtime), "ready", folder.name)

    def test_a_lock_file_is_made_private_and_one_that_is_there_keeps_its_rights(self):
        there = self.box / "there.lock"
        there.write_bytes(b"")
        there.chmod(0o644)
        for mask in MASKS:
            with self.subTest(umask=oct(mask)), umask(mask):
                made = self.box / f"{mask:o}.lock"
                for path in (made, there):
                    with file_lock(path):
                        pass
                self.assertEqual(oct(stat.S_IMODE(made.stat().st_mode)), "0o600")
                self.assertEqual(oct(stat.S_IMODE(there.stat().st_mode)), "0o644")

    def test_a_version_2_backup_is_restored_private(self):
        store = self.store(self.box / "backups")
        quiesced(self.db, self.paths, lambda proof: write_format_2(store, uid(40), proof))
        for mask in MASKS:
            with self.subTest(umask=oct(mask)), umask(mask):
                destination = self.box / f"{mask:o}/rehearsal"
                store.restore(uid(40), destination)
                # No record of rights: private, which gives the owner a write right that this original lacks.
                self.assertEqual(self.more_open(destination, self.original), ["files/closed 0700 (at most 0500)"])
                for name in ("files", "files/open", "files/closed", "files/private"):
                    self.assertEqual(stat.S_IMODE((destination / name).lstat().st_mode), 0o700, name)

    def test_a_recorded_right_that_is_not_valid_is_damage(self):
        store = self.store(self.box / "backups")
        self.backup(store, 50)
        folder = store.destination / uid(50)
        record, manifest = folder / "generation.json", folder / "installation/manifest.json"
        saved = record.read_bytes(), manifest.read_bytes()
        cases = [("authored", key, value) for key, value in (
            ("mode", 0o1755), ("mode", -1), ("mode", True), ("mode", "448"), ("path", "files/elsewhere"),
            ("path", "../outside"))]
        cases += [("parts", "mode", value) for value in (0o2700, "448", None)]
        for number, (component, key, value) in enumerate(cases):
            with self.subTest(component=component, key=key, value=value):
                record.write_bytes(saved[0])
                manifest.write_bytes(saved[1])
                data = json.loads(saved[0])
                if component == "authored":
                    # A record is put in where there is none, so that a reader that ignores it fails on that.
                    data["authored"].setdefault("folders", [{"path": "files", "mode": 0o700}])[0][key] = value
                else:
                    held = json.loads(saved[1])
                    held["folders"][0][key] = value
                    manifest.write_bytes(canonical_bytes(held) + b"\n")
                    data["installation"] = hashlib.sha256(manifest.read_bytes()).hexdigest()
                record.write_bytes(canonical_bytes(data) + b"\n")
                destination = self.box / f"rehearsal-{number}"
                with self.assertRaises(DomainError) as raised:
                    store.restore(uid(50), destination)
                self.assertEqual(raised.exception.code, "invalid_backup")
                self.assertFalse(destination.exists())

    def test_a_folder_that_does_not_take_its_rights_stays_private_and_is_named(self):
        store = self.store(self.box / "backups")
        self.backup(store, 80)
        for number, fault in enumerate((PermissionError(1, "Operation not permitted"), PrivateFileError("refused"))):
            with self.subTest(fault=type(fault).__name__):
                destination = self.box / f"rehearsal-{number}"
                refused = destination / "files/open"

                def set_private(target, *, set_rights=private_files.set_private, **options):
                    if target == refused:
                        raise fault  # stand-in: the system refuses this one folder
                    return set_rights(target, **options)

                with mock.patch.object(private_files, "set_private", set_private), \
                        self.assertLogs("qorqut.migration.snapshots", level="WARNING") as log:
                    result = store.restore(uid(80), destination)

                self.assertEqual(result.get("kept_private"), ["files/open"])
                self.assertEqual([record.getMessage() for record in log.records],
                                 ["restore_folders_kept_private count=1"])
                self.assertEqual(oct(stat.S_IMODE(refused.stat().st_mode)), "0o700")
                for name, mode in RECORDED.items():
                    path = destination.joinpath(*Path(name).parts[1:])
                    self.assertEqual(oct(stat.S_IMODE(path.stat().st_mode)), oct(0o700 if path == refused else mode), name)
                    self.assertEqual((path / "kept.txt").read_bytes(), b"kept", name)
                # What was restored is complete: no marker, a database that passes its check, the Context at its commit.
                self.assertFalse((destination / ".runtime/restore-incomplete.json").exists())
                self.assertEqual(self.db.validate_snapshot(Path(result["database"]))["record_counts"],
                                 result["record_counts"])
                context, runtime = (destination / path.relative_to(self.paths.operations)
                                    for path in (self.paths.context, self.paths.context_runtime))
                self.assertIsNone(initialization_problem(context))
                self.assertEqual(Context(context, runtime).git.head(), result["context"]["published_commit"])

    def test_another_error_while_the_rights_are_set_is_raised(self):
        store = self.store(self.box / "backups")
        self.backup(store, 81)
        refused = self.box / "rehearsal/files/open"

        def set_private(target, *, set_rights=private_files.set_private, **options):
            if target == refused:
                raise RuntimeError("stand-in: a fault of another kind")
            return set_rights(target, **options)

        with mock.patch.object(private_files, "set_private", set_private), self.assertRaises(RuntimeError):
            store.restore(uid(81), self.box / "rehearsal")

    def test_a_restore_leaves_the_umask_of_the_process_alone(self):
        store = self.store(self.box / "backups")
        self.backup(store, 60)
        seen = {}

        def other_thread():
            (self.box / "beside").write_bytes(b"made by another thread")
            seen["mask"] = current_umask()

        def place(*arguments, placed=installation_parts.place):
            thread = threading.Thread(target=other_thread)
            thread.start()
            thread.join(30)
            return placed(*arguments)

        with umask(0o002):
            with mock.patch.object(installation_parts, "place", place):
                store.restore(uid(60), self.box / "rehearsal")
            self.assertEqual(current_umask(), 0o002)
        self.assertEqual(seen["mask"], 0o002)
        self.assertEqual(stat.S_IMODE((self.box / "beside").stat().st_mode), 0o664)


if __name__ == "__main__":
    unittest.main()
