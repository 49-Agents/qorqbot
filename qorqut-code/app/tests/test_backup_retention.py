"""Retention over sealed generations of format 3 and format 2, including a pre-extension snapshot."""

from contextlib import closing, ExitStack, redirect_stderr
import errno
from functools import partial
import hashlib
import io
import json
import logging
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import UUID

from qorqut.bootstrap.context_repository import provision_context_repository
from qorqut.bootstrap.extension_tables import make_one
from qorqut.composition.assembly import host_assembly
from qorqut.composition.extension_tables import recorded
from qorqut.extensions import NO_EXTENSIONS
from qorqut.instance_paths import InstancePaths
from qorqut.service.changes import ChangeFeed
from qorqut.storage import full_recovery, installation_parts, recovery, versioning
from qorqut.storage.exports import build_exports, snapshot_connection
from qorqut.storage.versioning import NightlyMaintenance
from qorqut_operations.contracts import DomainError, canonical_bytes, canonical_hash
from qorqut_operations.storage import database as storage_database
from qorqut_operations.storage.admission import InstallationRecoveryLock, RecoveryAdmission
from qorqut_operations.storage.database import Database
from qorqut_operations.storage.locks import LockPaths
from qorqut_operations.storage.quiescence import KnownZeroWriters, QuiescenceProof, RecoveryQuiescer

from installed_instance import add_installation, quiesced, write_format_2
from test_extension_tables import ROW, edit_row


def uid(number):
    return str(UUID(int=number))


TIMES = {1: "2026-11-01T12:00:00Z", 2: "2026-11-02T12:00:00+00:00"}
PRUNE_TIMES = {1: TIMES[1], 3: "2026-11-01T14:00:00Z", 2: TIMES[2]}
INVALID = {"missing": ..., "null": None, "malformed": "private input\n" * 100,
           "naive": "2026-12-01T07:00:00", "date": "2026-12-01",
           "integer": 3, "list": [], "object": {},
           "underflow": "0001-01-01T00:00:00+01:00", "overflow": "9999-12-31T23:59:59-01:00"}
NOTES = "files/notes.txt"


def inventory(folder):
    return {path.relative_to(folder): hashlib.sha256(path.read_bytes()).digest()
            for path in folder.rglob("*") if path.is_file()}


def capture(db, paths, saved, number, earlier):
    """The generation in ``saved``, and the same state as a format 2 generation in ``earlier``."""
    label = f"Café {number}"
    (paths.operations / NOTES).write_bytes(label.encode("utf-8"))
    with db.transaction() as unit:
        unit.repository("principals").insert(dict(id=uid(number), kind="human", display_name=label, active=1))
        if number == 2:
            unit.repository("tablenote_items").insert(dict(id=uid(number), label=label))
    store = recovery.BackupStore(db, paths, saved, extensions=NO_EXTENSIONS, clock=lambda: TIMES[number])
    lock = InstallationRecoveryLock(paths.locks / "recovery")
    # There are no other writers in this disposable installation.
    host = SimpleNamespace(inventory_and_freeze=lambda timeout: QuiescenceProof("host", "frozen"),
                           thaw=lambda: None)
    quiescer = RecoveryQuiescer(
        db, admission=RecoveryAdmission(installation_lock=lock), installation_lock=lock, host_writers=host,
        background=KnownZeroWriters("jobs"), signoffs=KnownZeroWriters("signoffs"),
        browser_writers=KnownZeroWriters("browser"))
    with quiescer.quiesce() as proof:
        created = store.create(uid(number), barrier=proof)
    old = recovery.BackupStore(db, paths, earlier, extensions=NO_EXTENSIONS, clock=lambda: TIMES[number])
    with quiescer.quiesce() as proof:
        return created, write_format_2(old, uid(number), proof)


class BackupRetention(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        sandbox = tempfile.TemporaryDirectory()
        cls.addClassCleanup(sandbox.cleanup)
        cls.home = Path(sandbox.name).resolve()
        cls.saved, cls.earlier = cls.home / "saved", cls.home / "earlier"
        cls.paths = paths = InstancePaths(cls.home / "instance", {})
        paths.runtime.mkdir(mode=0o700, parents=True)
        paths.files.mkdir()
        cls.commit = provision_context_repository(paths).revision
        with closing(Database(paths.database, assembly=host_assembly(ChangeFeed())).initialize_target()) as db:
            add_installation(paths, db)
            cls.older, cls.older_2 = capture(db, paths, cls.saved, 1, cls.earlier)
        make_one(paths, NO_EXTENSIONS, ROW["id"], ROW)
        cls.assembly = host_assembly(ChangeFeed(), tables=recorded(paths.database))
        with closing(Database(paths.database, assembly=cls.assembly).open_existing()) as db:
            cls.newer, cls.newer_2 = capture(db, paths, cls.saved, 2, cls.earlier)
            db.backup(cls.home / "baseline.sqlite3")
        (paths.operations / NOTES).write_bytes(b"later edit")

    def setUp(self):
        # A busy computer makes the storage layer add its own line about a slow unit of work, at any time.
        # These tests count the lines of pruning, so that one line is left out and every other line still counts.
        def not_slow(record):
            return not str(record.msg).startswith("storage_transaction ")

        storage_database.LOGGER.addFilter(not_slow)
        self.addCleanup(storage_database.LOGGER.removeFilter, not_slow)
        self.box = Path(self.enterContext(tempfile.TemporaryDirectory(dir=self.home)))
        # Reset the operational backup_runs rows between tests, keeping the original root bindings.
        shutil.copyfile(self.home / "baseline.sqlite3", self.paths.database)
        self.db = self.enterContext(closing(Database(self.paths.database, assembly=self.assembly).open_existing()))

    def copies(self, times, version=3, into=None):
        destination = into or Path(self.enterContext(tempfile.TemporaryDirectory(dir=self.box)))
        source = self.saved if version == 3 else self.earlier
        for number, stamp in times.items():
            folder = destination / uid(number)
            shutil.copytree(source / uid(2 if number == 2 else 1), folder)
            manifest = folder / "generation.json"
            data = json.loads(manifest.read_bytes())
            data["generation_id"] = uid(number)
            if stamp is ...:
                del data["created_at"]
            else:
                data["created_at"] = stamp
            manifest.write_bytes(canonical_bytes(data) + b"\n")
        return recovery.BackupStore(self.db, self.paths, destination, extensions=NO_EXTENSIONS)

    def protected(self, store, numbers):
        with self.db.read() as unit:
            runs = unit.repository("backup_runs")
            return {n: (inventory(store.destination / uid(n)), runs.get(uid(n))) for n in numbers}

    def sealed(self, store, numbers):
        # Include directory entries and link targets without opening the linked files.
        files = {}
        for number in numbers:
            root = store.destination / uid(number)
            for path in (root, *root.rglob("*")):
                info = path.lstat()
                content = None
                if path.is_symlink():
                    content = path.readlink()
                elif path.is_file():
                    content = hashlib.sha256(path.read_bytes()).digest()
                files[path] = (info.st_mode, info.st_ino, info.st_mtime_ns, content)
        with self.db.read() as unit:
            return files, {n: unit.repository("backup_runs").get(uid(n)) for n in numbers}

    def test_confirmed_damage_uses_neither_daily_nor_weekly_slots(self):
        # Tuesday and Monday win days. Tuesday and Sunday win weeks. Only the older Sunday expires.
        damaged = {n: "2026-11-10T12:00:00Z" for n in (2, 6, 7, 8, 9, 10, 11, 12, 13)}
        store = self.copies({**PRUNE_TIMES, 4: TIMES[2], 5: "2026-11-03T12:00:00Z", **damaged})
        root = store.destination
        database = root / uid(2) / "state.sqlite3"
        edit_row(database, "bad json")
        manifest = database.parent / "generation.json"
        data = json.loads(manifest.read_bytes())
        data["database"]["checksum"] = hashlib.sha256(database.read_bytes()).hexdigest()
        manifest.write_bytes(canonical_bytes(data) + b"\n")
        for n, name in enumerate(("generation.json", "authored/manifest.json", "context/manifest.json"), 6):
            (root / uid(n) / name).write_bytes(b"private invalid manifest")
            (root / uid(n + 3) / name).unlink()
        # Reach the Context JSON reader past the capture digest check.
        manifest = root / uid(8) / "generation.json"
        data = json.loads(manifest.read_bytes())
        data["context"]["manifest_sha256"] = hashlib.sha256(b"private invalid manifest").hexdigest()
        manifest.write_bytes(canonical_bytes(data) + b"\n")
        (root / uid(12) / "generation.json").write_bytes(b"[]")
        (root / uid(13) / "authored/manifest.json").write_bytes(b"{}")
        before = self.sealed(store, [3, 4, 5, *damaged])
        stream = io.StringIO()
        with patch.object(logging.getLogger(), "handlers", []), redirect_stderr(stream):
            self.assertEqual(store.prune(daily=2, weekly=2), [uid(1)])
        self.assertEqual(self.sealed(store, [3, 4, 5, *damaged]), before)
        expected = [f"backup_prune_excluded generation={uid(n)} reason=invalid_backup" for n in damaged]
        self.assertCountEqual(stream.getvalue().splitlines(), expected)

    def damage_context_manifest(self, store, field):
        root = store.destination / uid(2)
        manifest = root / "context/manifest.json"
        data = json.loads(manifest.read_bytes())
        if field == "complete":
            data[field] = False
        elif field == "component":
            data[field] = None
        elif field == "refs":
            data["git"][field] = []
        else:
            del data[field]
        payload = canonical_bytes(data) + b"\n"
        manifest.write_bytes(payload)
        generation = root / "generation.json"
        metadata = json.loads(generation.read_bytes())
        metadata["context"]["manifest_sha256"] = hashlib.sha256(payload).hexdigest()
        generation.write_bytes(canonical_bytes(metadata) + b"\n")

    def test_context_shape_refusals_with_matching_digests_are_excluded(self):
        for field, kind in (("complete", ValueError), ("format", KeyError),
                            ("component", TypeError), ("refs", StopIteration)):
            with self.subTest(field=field):
                store = self.copies(TIMES)
                self.damage_context_manifest(store, field)
                before = self.sealed(store, TIMES)
                with self.assertRaises(DomainError) as raised:
                    store.verify(uid(2))
                self.assertEqual(raised.exception.code, "invalid_backup")
                refusal = raised.exception.__cause__
                self.assertEqual(refusal.code, "invalid_capture")
                self.assertIs(type(refusal.__cause__), kind)
                stream = io.StringIO()
                with patch.object(logging.getLogger(), "handlers", []), redirect_stderr(stream):
                    self.assertEqual(store.prune(daily=1, weekly=1), [])
                self.assertEqual(stream.getvalue(), f"backup_prune_excluded generation={uid(2)} reason=invalid_backup\n")
                self.assertEqual(self.sealed(store, TIMES), before)
                self.assertEqual(store.verify(uid(1)), self.older)

    def test_project_mismatch_with_matching_fingerprint_excludes_only_that_generation(self):
        store = self.copies(PRUNE_TIMES)
        root = store.destination / uid(2)
        authored = root / "authored/manifest.json"
        data = json.loads(authored.read_bytes())
        data["projects"] = [{"slug": "extra", "root": "projects/extra"}]
        authored.write_bytes(canonical_bytes(data) + b"\n")
        manifest = root / "generation.json"
        metadata = json.loads(manifest.read_bytes())
        metadata["authored"]["fingerprint"] = canonical_hash(data)
        manifest.write_bytes(canonical_bytes(metadata) + b"\n")
        before = self.sealed(store, [2, 3])
        with self.assertRaises(DomainError) as raised:
            store.verify(uid(2))
        self.assertEqual(raised.exception.code, "invalid_backup")
        self.assertIsInstance(raised.exception.__cause__, ValueError)
        self.assertEqual(str(raised.exception.__cause__),
                         "The authored projects differ from the captured database and the instance layout")
        self.check_exclusions(store, [2], [uid(1)])
        self.assertEqual(self.sealed(store, [2, 3]), before)

    def test_wrong_type_context_pack_is_reported_and_preserved(self):
        store = self.copies({**PRUNE_TIMES, 4: TIMES[2], 5: TIMES[2]})
        for n, name in ((2, "context/git/objects.pack"), (4, "context/manifest.json"), (5, "authored/manifest.json")):
            root = store.destination / uid(n)
            entry = root / name
            original = entry.rename(root / "original")
            try:
                entry.symlink_to(original)
            except OSError as error:
                if getattr(error, "winerror", None) == 1314:
                    self.skipTest("This account cannot create Windows symlinks")
                raise
        before = self.sealed(store, [2, 3, 4, 5])
        stream = io.StringIO()
        with patch.object(logging.getLogger(), "handlers", []), redirect_stderr(stream):
            self.assertEqual(store.prune(daily=1, weekly=1), [uid(1)])
        self.assertEqual(self.sealed(store, [2, 3, 4, 5]), before)
        expected = [f"backup_prune_excluded generation={uid(n)} reason=invalid_backup" for n in (2, 4, 5)]
        self.assertCountEqual(stream.getvalue().splitlines(), expected)

    def damage(self, kind, root):
        """Damage one sealed generation and leave everything else, including saved digests, as it was."""
        listed, extra = root / "context/git/logs/HEAD", root / "context/unlisted"
        if kind.startswith("listed"):
            self.assertTrue(listed.is_file())
            listed.unlink()
        entry = listed if kind.startswith("listed") else extra
        if kind.endswith("link"):
            try:
                entry.symlink_to(root / "generation.json")
            except OSError as error:
                if getattr(error, "winerror", None) == 1314:
                    self.skipTest("This account cannot create Windows symlinks")
                raise
        elif kind.endswith("pipe"):
            if not hasattr(os, "mkfifo"):
                self.skipTest("This platform has no named pipes")
            os.mkfifo(entry)
        elif kind == "archive header":
            entry = root / "authored/sources.tar"
            data = bytearray(entry.read_bytes())
            data[148:156] = b"garbage!"
            entry.write_bytes(data)
        else:
            entry = root / "generation.json"
            text = entry.read_text(encoding="utf-8")
            self.assertEqual(text.count('"schema_version":3'), 1)
            entry.write_text(text.replace('"schema_version":3', '"schema_version":' + "9" * 5000), encoding="utf-8")
        return entry

    def test_confirmed_link_archive_and_number_damage_is_reported_and_kept(self):
        for kind in ("listed link", "listed pipe", "unlisted link", "unlisted pipe", "archive header", "number"):
            with self.subTest(damage=kind):
                # Were the damaged newest copy counted, generation 3 would expire with generation 1.
                store = self.copies(PRUNE_TIMES)
                self.damage(kind, store.destination / uid(2))
                with self.assertRaises(DomainError):
                    store.verify(uid(2))
                before = self.sealed(store, [2, 3])
                for removed in ([uid(1)], []):
                    stream = io.StringIO()
                    with patch.object(logging.getLogger(), "handlers", []), redirect_stderr(stream):
                        self.assertEqual(store.prune(daily=1, weekly=1), removed)
                    self.assertEqual(stream.getvalue(),
                                     f"backup_prune_excluded generation={uid(2)} reason=invalid_backup\n")
                    self.assertEqual(self.sealed(store, [2, 3]), before)

    def check_exclusions(self, store, excluded, removed):
        before = self.protected(store, excluded)
        self.assertTrue(all(files for files, _ in before.values()))
        stream = io.StringIO()
        # Exercise ordinary warnings on stderr without installing a log handler.
        with patch.object(logging.getLogger(), "handlers", []), redirect_stderr(stream):
            actual = store.prune(daily=1, weekly=1)
        self.assertEqual(actual, removed)
        self.assertEqual(self.protected(store, excluded), before)
        lines = stream.getvalue().splitlines()
        self.assertEqual(len(lines), len(excluded))
        for number in excluded:
            prefix = f"backup_prune_excluded generation={uid(number)} reason="
            self.assertTrue(any(line in (prefix + "invalid_created_at", prefix + "invalid_backup",
                                        prefix + "unsupported_schema") for line in lines))

    def test_verify_rejects_each_invalid_time(self):
        cases = dict(enumerate(INVALID.values(), 10))
        store = self.copies(cases)
        before = self.protected(store, cases)
        for number, name in enumerate(INVALID, 10):
            with self.subTest(invalid=name):
                with self.assertRaises(DomainError) as raised:
                    store.verify(uid(number))
                self.assertEqual(raised.exception.code, "invalid_backup")
        self.assertEqual(self.protected(store, cases), before)

    def test_each_invalid_time_is_reported_and_kept_outside_retention(self):
        for name, value in INVALID.items():
            with self.subTest(invalid=name):
                store = self.copies({2: TIMES[2], 3: value, 1: TIMES[1]})
                self.check_exclusions(store, [3], [uid(1)])
                self.assertEqual(store.verify(uid(2)), self.newer)
                self.assertFalse((store.destination / uid(1)).exists())

    def test_only_naive_times_neither_generation_expires(self):
        store = self.copies({1: "2026-11-01T12:00:00", 2: "2026-11-02T12:00:00"})
        self.check_exclusions(store, [1, 2], [])
        self.check_exclusions(store, [1, 2], [])

    def test_non_time_damage_is_reported_without_private_content(self):
        damaged = {n: "2026-12-05T02:00:00Z" for n in range(3, 10)}
        store = self.copies({**TIMES, **damaged})
        root = store.destination
        (root / uid(3) / "generation.json").unlink()
        (root / uid(4) / "state.sqlite3").write_bytes(b"wrong checksum")
        (root / uid(5) / "authored/manifest.json").write_bytes(b"private invalid manifest")
        (root / uid(6) / "context/manifest.json").unlink()
        (root / uid(7) / "generation.json").write_bytes((root / uid(1) / "generation.json").read_bytes())
        (root / uid(8) / "authored/sources.tar").write_bytes(b"bad archive")
        (root / uid(9) / "authored").rename(root / uid(9) / "misplaced")
        (root / uid(9) / "authored").write_bytes(b"wrong type")
        (root / "private unrelated folder").mkdir()
        self.check_exclusions(store, damaged, [uid(1)])
        self.assertEqual(store.verify(uid(2)), self.newer)

    def test_unsupported_schema_and_corrupt_database_with_matching_digests(self):
        store = self.copies({**TIMES, 3: TIMES[2], 4: TIMES[2]})
        for number in (3, 4):
            folder = store.destination / uid(number)
            database = folder / "state.sqlite3"
            if number == 3:
                with closing(sqlite3.connect(database)) as connection:
                    connection.execute("PRAGMA user_version = 123456789")
            else:
                database.write_bytes(b"not a database" * 100)
            manifest = folder / "generation.json"
            data = json.loads(manifest.read_bytes())
            data["database"]["checksum"] = hashlib.sha256(database.read_bytes()).hexdigest()
            manifest.write_bytes(canonical_bytes(data) + b"\n")
        before = self.protected(store, [3, 4])
        for number, code in ((3, "unsupported_schema"), (4, "invalid_backup")):
            with self.assertRaises(DomainError) as raised:
                store.verify(uid(number))
            self.assertEqual(raised.exception.code, code)
        self.assertEqual(self.protected(store, [3, 4]), before)
        self.check_exclusions(store, [3, 4], [uid(1)])

    def watch_scratch(self):
        folders, self.copied = [], []
        copy = recovery._verification_copy

        def observe(database, checksum, folder):
            self.assertFalse(any(previous.exists() for previous in folders))
            folders.append(folder)
            self.copied.append(database.name)
            return copy(database, checksum, folder)

        self.enterContext(patch.object(recovery, "_verification_copy", observe))
        self.addCleanup(lambda: self.assertFalse(any(folder.exists() for folder in folders)))
        self.addCleanup(self.assertTrue, folders)
        return folders

    def without_sidecars(self, number):
        store = self.copies(TIMES)
        for suffix in ("-wal", "-shm"):
            (store.destination / uid(number) / ("state.sqlite3" + suffix)).unlink(missing_ok=True)
        return store

    def nightly_for_older(self, store):
        job = NightlyMaintenance(self.db, self.paths, backup_destination=store.destination,
                                 locks=LockPaths.under(self.paths.locks), extensions=NO_EXTENSIONS)
        self.addCleanup(job.receipt_path(uid(1)).unlink, missing_ok=True)
        return job, SimpleNamespace(project_id=None, job={"id": uid(1)}, check=lambda: None)

    def test_restore_source_inventory(self):
        self.watch_scratch()
        store = self.without_sidecars(2)
        before = self.sealed(store, TIMES)
        target = self.box / "rehearsal"
        result = store.restore(uid(2), target)
        self.assertEqual(result["state"], "closed")
        self.assertEqual(result["context"]["published_commit"], self.commit)
        self.assertEqual(result["context"]["manifest_sha256"], self.newer["context"]["manifest_sha256"])
        self.assertEqual((target / NOTES).read_bytes(), "Café 2".encode("utf-8"))
        with closing(snapshot_connection(result["database"])) as db:
            self.assertEqual(db.execute("SELECT label FROM tablenote_items").fetchone()[0], "Café 2")
        after = self.sealed(store, TIMES)
        self.assertEqual(set(before[0]), set(after[0]))
        self.assertEqual(before, after)

    def test_nightly_source_inventory(self):
        self.watch_scratch()
        store = self.without_sidecars(1)
        job, control = self.nightly_for_older(store)
        before = self.sealed(store, TIMES)
        with patch.object(job.versioner, "version") as version:
            result = job.run(control, {}).data
        version.assert_not_called()
        self.assertEqual(result, {
            "generation": uid(1), "checksum": self.older["database"]["checksum"],
            "exports": {key: self.older["exports"][key] for key in ("fingerprint", "record_counts")},
            "versioning": {"enabled": False}, "retention": {"daily": 7, "weekly": 4, "removed": []},
            "complete": True, "left_out": installation_parts.left_out(), "not_recognised": [], "not_saved": [],
            "working": []})
        records = json.loads((self.paths.operations / "exports/principals.json").read_bytes())["records"]
        self.assertEqual([(row["id"], row["display_name"]) for row in records], [(uid(1), "Café 1")])
        receipt = job.receipt_path(uid(1)).read_bytes()
        self.assertEqual(json.loads(receipt)["result"], result)
        control.check = lambda: self.fail("A completed job cannot run again")
        self.assertEqual(job.run(control, {}).data, result)
        self.assertEqual(job.receipt_path(uid(1)).read_bytes(), receipt)
        after = self.sealed(store, TIMES)
        self.assertEqual(set(before[0]), set(after[0]))
        self.assertEqual(before, after)

    def test_restore_and_nightly_read_committed_wal_before_checkpoint(self):
        store = self.without_sidecars(1)
        folder = store.destination / uid(1)
        writer = self.box / "writer.sqlite3"
        shutil.copyfile(folder / "state.sqlite3", writer)
        # Use the pre-extension host's SQL functions and inbox finalizer. Keep the writer open
        # until the committed WAL has been copied, before the last connection checkpoints it.
        with closing(Database(writer, assembly=host_assembly(ChangeFeed())).open_existing()) as db:
            with db.transaction() as unit:
                unit.connection.execute("PRAGMA wal_autocheckpoint = 0")
                unit.repository("principals").insert(dict(id=uid(5), kind="human", display_name="WAL only", active=1))
                pending = unit.connection.execute(
                    "SELECT source_type, action, json_extract(after_json, '$.id') FROM inbox_changes")
                self.assertEqual([tuple(row) for row in pending], [("principals", "insert", uid(5))])
            counts = db.validate_snapshot(writer)["record_counts"]
            self.assertEqual(counts["inbox_changes"], 0)
            self.assertEqual(counts["principals"], 2)
            expected = build_exports(writer, self.paths)
            self.assertEqual(writer.read_bytes(), (folder / "state.sqlite3").read_bytes())
            shutil.copyfile(self.box / "writer.sqlite3-wal", folder / "state.sqlite3-wal")
        self.assertGreater((folder / "state.sqlite3-wal").stat().st_size, 32)
        self.assertNotIn(b"WAL only", (folder / "state.sqlite3").read_bytes())
        self.assertIn(b"WAL only", (folder / "state.sqlite3-wal").read_bytes())
        manifest = folder / "generation.json"
        data = json.loads(manifest.read_bytes())
        data["database"]["record_counts"] = counts
        data["exports"].update(fingerprint=expected.fingerprint, record_counts=expected.counts)
        manifest.write_bytes(canonical_bytes(data) + b"\n")
        before = self.sealed(store, TIMES)

        folders = self.watch_scratch()
        target = self.box / "previous"
        result = store.restore(uid(1), target)
        # Verification, then restore: each copies the database and then checks the one store of the saved parts.
        self.assertEqual(self.copied, ["state.sqlite3", "agentic_state.sqlite3"] * 2)
        self.assertEqual(len(folders), 4)
        self.assertEqual(result["context"]["published_commit"], self.commit)
        self.assertEqual((target / NOTES).read_bytes(), "Café 1".encode("utf-8"))
        with closing(snapshot_connection(result["database"])) as db:
            self.assertFalse(recorded(db))
            rows = db.execute("SELECT id, display_name FROM principals ORDER BY id")
            self.assertEqual([tuple(row) for row in rows], [(uid(1), "Café 1"), (uid(5), "WAL only")])
        self.assertEqual(self.sealed(store, TIMES), before)

        job, control = self.nightly_for_older(store)
        prune = job.backups.prune

        def retention():
            # Nightly verification (the database and the one store) and export (the database) have both finished.
            self.assertEqual(self.copied[4:], ["state.sqlite3", "agentic_state.sqlite3", "state.sqlite3"])
            self.assertEqual(len(folders), 7)
            self.assertFalse(any(path.exists() for path in folders))
            return prune()

        with patch.object(job.backups, "prune", retention):
            receipt = job.run(control, {}).data
        self.assertEqual(receipt["exports"], {"fingerprint": expected.fingerprint, "record_counts": expected.counts})
        self.assertEqual(job.read_receipt(uid(1))["result"], receipt)
        for name, content in expected.files.items():
            self.assertEqual((self.paths.operations / name).read_bytes(), content)
        self.assertIn(b"WAL only", expected.files["exports/principals.json"])
        self.assertEqual(self.sealed(store, TIMES), before)

    def check_late_failure(self, store, operation, phase):
        # Arm the interruption only after the real database, authored files and Context passed verification.
        verify = store.verify
        if phase == "copy":
            journal = store.destination / uid(1) / "state.sqlite3-journal"
            journal.touch()
            failure = OSError(errno.EIO, "journal read interrupted")
            open_read = recovery.private_files.open_read

            def read(folder, name, **kwargs):
                if folder == journal.parent and name == journal.name:
                    raise failure
                return open_read(folder, name, **kwargs)

            interrupt = patch.object(recovery.private_files, "open_read", read)
        else:
            failure = sqlite3.OperationalError("snapshot read interrupted")

            class InterruptedReader(sqlite3.Connection):
                def execute(self, sql, *args, **kwargs):
                    cursor = super().execute(sql, *args, **kwargs)
                    if sql.startswith("SELECT "):
                        raise failure
                    return cursor

            interrupt = patch.object(sqlite3, "connect", partial(sqlite3.connect, factory=InterruptedReader))

        def attempt():
            with ExitStack() as faults:
                def verified(identity):
                    metadata = verify(identity)
                    faults.enter_context(interrupt)
                    return metadata

                faults.enter_context(patch.object(store, "verify", verified))
                operation()

        before = self.sealed(store, TIMES)
        self.check_failure(store, failure, attempt)
        self.assertEqual(self.sealed(store, TIMES), before)

    def test_restore_copy_and_read_failures_after_verification(self):
        self.watch_scratch()
        store = self.without_sidecars(1)
        unrelated = self.box / "keep"
        unrelated.write_bytes(b"unrelated")
        for phase in ("copy", "read"):
            with self.subTest(phase=phase):
                target = self.box / phase
                if phase == "read":
                    target.mkdir()
                    original = target.stat()
                self.check_late_failure(store, lambda: store.restore(uid(1), target), phase)
                if phase == "read":
                    self.assertEqual(target.stat().st_ino, original.st_ino)
                    self.assertEqual(list(target.iterdir()), [])
                else:
                    self.assertFalse(target.exists())
                self.assertEqual(unrelated.read_bytes(), b"unrelated")
                self.assertEqual(list(self.box.glob(".restore-*")), [])

    def test_nightly_refuses_failed_reads_and_wrong_fingerprint_before_publication(self):
        self.watch_scratch()
        store = self.without_sidecars(1)
        job, control = self.nightly_for_older(store)
        previous = inventory(self.paths.operations / "exports")
        with (patch.object(versioning, "publish_exports") as publish, patch.object(job.backups, "prune") as prune,
              patch.object(job.versioner, "version") as version):
            for phase in ("copy", "read"):
                with self.subTest(phase=phase):
                    self.check_late_failure(job.backups, lambda: job.run(control, {}), phase)
                    self.assertNotIn("result", job.read_receipt(uid(1)))
            manifest = store.destination / uid(1) / "generation.json"
            data = json.loads(manifest.read_bytes())
            data["exports"]["fingerprint"] = "0" * 64
            manifest.write_bytes(canonical_bytes(data) + b"\n")
            before = self.sealed(store, TIMES)
            with self.assertRaises(DomainError) as raised:
                job.run(control, {})
            self.assertEqual(raised.exception.code, "invalid_backup")
            self.assertNotIn("result", job.read_receipt(uid(1)))
            self.assertEqual(self.sealed(store, TIMES), before)
            publish.assert_not_called()
            version.assert_not_called()
            prune.assert_not_called()
        self.assertEqual(inventory(self.paths.operations / "exports"), previous)

    def test_verification_and_prune_do_not_create_missing_sidecars(self):
        self.watch_scratch()
        for missing in (("-wal",), ("-shm",), ("-wal", "-shm")):
            with self.subTest(missing=missing):
                store = self.copies(TIMES)
                for suffix in missing:
                    (store.destination / uid(2) / ("state.sqlite3" + suffix)).unlink(missing_ok=True)
                before = self.protected(store, TIMES)
                self.assertEqual(store.verify(uid(2)), self.newer)
                self.assertEqual(store.prune(), [])
                self.assertEqual(self.protected(store, TIMES), before)

    def test_verification_counts_committed_wal_rows_without_modifying_the_generation(self):
        store = self.copies(TIMES)
        folder = store.destination / uid(2)
        writer = self.box / "writer.sqlite3"
        shutil.copyfile(folder / "state.sqlite3", writer)
        with closing(sqlite3.connect(writer)) as connection:
            connection.execute("PRAGMA wal_autocheckpoint = 0")
            connection.execute("INSERT INTO tablenote_items (id, label) VALUES (?, ?)", (uid(5), "pending checkpoint"))
            connection.commit()
            self.assertEqual(writer.read_bytes(), (folder / "state.sqlite3").read_bytes())
            shutil.copyfile(self.box / "writer.sqlite3-wal", folder / "state.sqlite3-wal")
        self.assertGreater((folder / "state.sqlite3-wal").stat().st_size, 0)
        (folder / "state.sqlite3-shm").unlink(missing_ok=True)
        # The second row exists only in the WAL. Ignoring it must fail row-count verification.
        manifest = folder / "generation.json"
        data = json.loads(manifest.read_bytes())
        data["database"]["record_counts"]["tablenote_items"] += 1
        manifest.write_bytes(canonical_bytes(data) + b"\n")
        before = self.protected(store, [2])
        self.assertEqual(store.verify(uid(2)), {**data, "complete": True})
        self.assertEqual(store.prune(daily=1, weekly=1), [uid(1)])
        self.assertEqual(self.protected(store, [2]), before)

    def test_mixed_order_and_replay_restore_newest_verified_copy(self):
        bad = dict(enumerate(INVALID.values(), 10))
        for version, newer in ((3, self.newer), (2, self.newer_2)):
            with self.subTest(version=version):
                store = self.copies({2: TIMES[2], **bad, 1: TIMES[1], 20: "2026-12-05T02:00:00Z"}, version)
                (store.destination / uid(20) / "state.sqlite3").write_bytes(b"wrong checksum")
                self.check_exclusions(store, [*bad, 20], [uid(1)])
                self.check_exclusions(store, [*bad, 20], [])
                self.check_restore(store, 2, newer, version)

    def check_restore(self, store, number, metadata, version):
        identity = uid(number)
        self.assertEqual(store.verify(identity), metadata)
        self.assertEqual((metadata["schema_version"], metadata["complete"]), (version, version == 3))
        target = self.box / f"rehearsal-{version}"
        result = store.restore(identity, target)
        self.assertEqual(result["state"], "closed")
        self.assertEqual(result["context"]["published_commit"], self.commit)
        self.assertEqual(result["context"]["manifest_sha256"], metadata["context"]["manifest_sha256"])
        self.assertFalse((target / ".runtime/restore-incomplete.json").exists())
        self.assertEqual((target / NOTES).read_bytes(), f"Café {number}".encode("utf-8"))
        self.assertEqual((self.paths.operations / NOTES).read_bytes(), b"later edit")
        for path in (store.destination / identity / "state.sqlite3", result["database"]):
            with closing(snapshot_connection(path)) as conn:
                rows = conn.execute("SELECT id, display_name FROM principals ORDER BY id")
                self.assertEqual([tuple(row) for row in rows], [(uid(i), f"Café {i}") for i in range(1, number + 1)])
                self.assertEqual(bool(recorded(conn)), number == 2)
                if number == 2:
                    self.assertEqual(conn.execute("SELECT label FROM tablenote_items").fetchone()[0], "Café 2")

    def test_pre_extension_generation_can_win_and_restore(self):
        for version, older in ((3, self.older), (2, self.older_2)):
            with self.subTest(version=version):
                store = self.copies({2: "2026-11-01T13:00:00+02:00", 1: TIMES[1]}, version)
                self.assertEqual(store.prune(daily=1, weekly=1), [uid(2)])
                self.check_restore(store, 1, older, version)

    def test_a_format_2_generation_is_never_said_to_be_complete(self):
        store = self.copies({1: TIMES[1]}, 2)
        record = json.loads((store.destination / uid(1) / "generation.json").read_bytes())
        said = {
            **record,
            "complete": False,
            "contents": {part.name: {"state": "missing", "name": part.owner} for part in installation_parts.SAVED},
            "left_out": installation_parts.left_out(),
            "not_recognised": [],
            "not_saved": [],
            "working": [],
        }
        self.assertEqual(store.verify(uid(1)), said)

        # A second create of the sealed generation only verifies it, and records what it then says.
        self.assertEqual(quiesced(self.db, self.paths, lambda proof: store.create(uid(1), barrier=proof)), said)
        with self.db.read() as unit:
            row = unit.repository("backup_runs").get(uid(1))
        self.assertEqual(
            {key: row[key] for key in ("path", "state", "schema_version", "checksum", "manifest_json", "error_json")},
            {"path": str(store.destination / uid(1)), "state": "complete",
             "schema_version": record["database"]["schema_version"], "checksum": record["database"]["checksum"],
             "manifest_json": said, "error_json": None})

    def test_each_format_is_counted_and_pruned_apart(self):
        store = self.copies({1: "2026-11-01T01:00:00Z", 3: "2026-11-01T02:00:00Z"}, 2)
        self.copies({2: "2026-11-01T03:00:00Z", 4: "2026-11-01T04:00:00Z"}, 3, into=store.destination)
        self.assertEqual(store.prune(daily=1, weekly=1), [uid(1), uid(2)])
        self.assertEqual(sorted(item.name for item in store.destination.iterdir()), [uid(3), uid(4)])

    def test_dates_and_iso_weeks_use_utc(self):
        dates = {1: "2026-11-01T21:00:00Z", 2: "2026-11-01T23:45:00-01:00", 3: "2026-11-02T01:30:00+01:00"}
        for daily, weekly in ((2, 1), (1, 2)):
            with self.subTest(daily=daily, weekly=weekly):
                store = self.copies(dates)
                self.assertEqual(store.prune(daily=daily, weekly=weekly), [uid(3)])
                self.assertEqual(store.prune(daily=daily, weekly=weekly), [])

    def test_union_across_iso_year_boundary(self):
        # Friday and Thursday win days. Friday and the preceding Sunday win weeks.
        store = self.copies({4: "2026-12-30T23:00:00Z", 5: "2026-12-27T23:00:00Z",
                             2: "2026-12-31T16:00:00Z", 1: "2027-01-01T00:30:00Z",
                             3: "2026-12-31T15:00:00Z"})
        self.assertEqual(store.prune(daily=2, weekly=2), [uid(3), uid(4)])
        self.assertEqual({p.name for p in store.destination.iterdir()}, {uid(1), uid(2), uid(5)})

    def test_equal_instants_keep_greatest_uuid(self):
        store = self.copies({3: "2026-11-02T14:00:00+02:00", 1: "2026-11-02T12:00:00Z", 2: TIMES[2]})
        self.assertEqual(store.prune(daily=1, weekly=1), [uid(1), uid(2)])
        self.assertEqual([p.name for p in store.destination.iterdir()], [uid(3)])

    def test_supported_offsets_and_representable_utc_limits_preserve_original_text(self):
        dates = {1: "0001-01-01T01:00:00+01:00", 2: "9999-12-31T22:59:59.999999-01:00",
                 3: "2026-11-02 10:01:00.123456+05:30", 4: "2026-11-02T04:31:00.123455Z"}
        store = self.copies(dates)
        for number, stamp in dates.items():
            self.assertEqual(store.verify(uid(number))["created_at"], stamp)
        self.assertEqual(store.prune(), [uid(4)])

    def check_failure(self, store, error, operation):
        before = self.protected(store, TIMES)
        stream = io.StringIO()
        with redirect_stderr(stream), self.assertRaises((DomainError, OSError, sqlite3.Error)) as raised:
            operation()
        cause = raised.exception
        while cause.__cause__ is not None:
            cause = cause.__cause__
        self.assertIs(cause, error)
        self.assertNotIn("backup_prune_excluded", stream.getvalue())
        self.assertNotIn(str(self.home), stream.getvalue())
        self.assertNotIn(str(error), stream.getvalue())
        self.assertEqual(self.protected(store, TIMES), before)

    def pruned_keeping(self, store, excluded):
        """Prune finishes, keeps every generation that could not be verified and names each in one line."""
        before = self.protected(store, TIMES)
        with self.assertLogs("qorqut.storage.recovery", level="WARNING") as log:
            self.assertEqual(store.prune(daily=1, weekly=1), [])
        self.assertEqual(len(log.output), len(excluded))
        for number in excluded:
            self.assertTrue(any(f"backup_prune_excluded generation={uid(number)} reason=" in line for line in log.output))
        self.assertFalse(any(str(self.home) in line for line in log.output))
        self.assertEqual(self.protected(store, TIMES), before)

    def test_any_failed_check_keeps_that_generation_and_prunes_only_what_a_full_pass_would(self):
        # A full pass removes generation 1 (generation 2 wins the one day and the one week).
        self.watch_scratch()
        store = self.copies(TIMES)
        original = recovery.private_files.open_read
        busy = sqlite3.OperationalError("busy")
        busy.sqlite_errorcode = sqlite3.SQLITE_BUSY
        for failure in (OSError(errno.EIO, "private read error"), PermissionError(errno.EACCES, "denied"),
                        busy, RuntimeError("unknown"), DomainError("timeout", "unfinished job")):
            with self.subTest(failure=type(failure).__name__):
                def check(path, original=recovery.verify_snapshot, failure=failure):
                    if path.parent.name == uid(2):
                        raise failure
                    return original(path)

                with patch.object(recovery, "verify_snapshot", check):
                    self.pruned_keeping(store, [2])
        for suffix, code in (("-journal", errno.EIO), ("-wal", errno.ENOENT), ("-shm", errno.EACCES)):
            with self.subTest(sidecar=suffix):
                component = store.destination / uid(2) / ("state.sqlite3" + suffix)
                component.touch()
                error = OSError(code, "failed during copy", str(component))

                def read(folder, name, **kwargs):
                    if folder == component.parent and name == component.name:
                        raise error
                    return original(folder, name, **kwargs)

                with patch.object(recovery.private_files, "open_read", read):
                    self.pruned_keeping(store, [2])
        for patched in (patch.object(recovery.private_files, "create_file", side_effect=OSError(errno.ENOSPC, "no room")),
                        patch.object(recovery.private_files, "temporary_folder",
                                     side_effect=FileNotFoundError(errno.ENOENT, "no temporary directory")),
                        patch.object(shutil, "copyfileobj", side_effect=ValueError("stream closed during copy")),
                        patch.object(shutil, "copyfileobj", return_value=None)):
            with self.subTest(failure=str(patched.attribute)), patched:
                self.pruned_keeping(store, [1, 2])
        self.assertEqual(store.prune(daily=1, weekly=1), [uid(1)])

    def test_first_composition_read_must_succeed_for_restore_and_keeps_the_generation_in_prune(self):
        # A restore would accept this snapshot with the running composition if the failed read were ignored.
        store = self.copies(TIMES)
        target = self.box / "full"
        error = sqlite3.OperationalError("synthetic lock")
        error.sqlite_errorcode = sqlite3.SQLITE_LOCKED

        def interrupted(connection):
            if connection.execute("SELECT 1 FROM sqlite_master WHERE name='tablenote_items'").fetchone():
                raise error
            return recorded(connection)

        def attempt():
            full = SimpleNamespace(database=self.db, extensions=NO_EXTENSIONS, paths=self.paths,
                                   root=store.root, database_relative=Path(store.database_relative),
                                   context=store.context)
            full_recovery.FullRecoveryStore._restore_authority(full, store.destination / uid(2), uid(2), target)

        with patch.object(recovery, "recorded", interrupted):
            self.check_failure(store, error, attempt)
            self.pruned_keeping(store, [2])
        self.assertFalse((target / store.database_relative).exists())
        self.assertFalse((target / ".runtime/restore-incomplete.json").exists())

    def test_nightly_failure_then_successful_prune_and_exact_receipt_replay(self):
        store = self.copies({1: "2026-11-02T11:59:59Z", 3: None, 2: TIMES[2]})
        job = NightlyMaintenance(self.db, self.paths, backup_destination=store.destination,
                                 locks=LockPaths.under(self.paths.locks), extensions=NO_EXTENSIONS)
        control = SimpleNamespace(project_id=None, job={"id": uid(2)}, check=lambda: None)
        failure = OSError(errno.EIO, "unavailable")
        with patch.object(job.backups, "prune", side_effect=failure):
            self.check_failure(store, failure, lambda: job.run(control, {}))
        self.assertNotIn("result", job.read_receipt(uid(2)))
        before = self.protected(store, [3])
        with self.assertLogs("qorqut.storage.recovery", level="WARNING") as log:
            result = job.run(control, {}).data
        self.assertIn(uid(3), log.output[0])
        self.assertEqual(self.protected(store, [3]), before)
        self.assertEqual(set(result), {"generation", "checksum", "exports", "versioning", "retention",
                                       "complete", "left_out", "not_recognised", "not_saved", "working"})
        self.assertEqual(
            {key: result[key] for key in ("complete", "left_out", "not_recognised", "not_saved", "working")},
            {"complete": True, "left_out": installation_parts.left_out(), "not_recognised": [], "not_saved": [],
             "working": []})
        self.assertEqual(result["retention"], {"daily": 7, "weekly": 4, "removed": [uid(1)]})
        receipt = job.receipt_path(uid(2))
        completed = receipt.read_bytes()
        self.assertEqual(json.loads(completed)["result"], result)
        control.check = lambda: self.fail("A completed job cannot run again")
        self.assertEqual(job.run(control, {}).data, result)
        self.assertEqual(receipt.read_bytes(), completed)

    def test_nightly_completes_with_an_older_damaged_archive(self):
        store = self.copies({1: "2026-11-02T11:59:59Z", 3: "2026-11-02T11:00:00Z", 4: TIMES[2]})
        self.damage("archive header", store.destination / uid(3))
        job = NightlyMaintenance(self.db, self.paths, backup_destination=store.destination,
                                 locks=LockPaths.under(self.paths.locks), extensions=NO_EXTENSIONS)
        control = SimpleNamespace(project_id=None, job={"id": uid(4)}, check=lambda: None)
        before = self.sealed(store, [3])
        stream = io.StringIO()
        with patch.object(logging.getLogger(), "handlers", []), redirect_stderr(stream):
            result = job.run(control, {}).data
        self.assertEqual(result["retention"], {"daily": 7, "weekly": 4, "removed": [uid(1)]})
        self.assertEqual(stream.getvalue(), f"backup_prune_excluded generation={uid(3)} reason=invalid_backup\n")
        self.assertEqual(self.sealed(store, [3]), before)


if __name__ == "__main__":
    unittest.main()
