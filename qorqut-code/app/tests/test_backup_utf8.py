"""Backup JSON stays UTF-8 when the host's default text encoding differs."""

from contextlib import closing
import hashlib
import json
from pathlib import Path
import subprocess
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
from qorqut.storage.exports import build_exports, snapshot_connection
from qorqut.storage.recovery import BackupStore
from qorqut.storage.versioning import GitVersioner, HISTORY_REF, NightlyMaintenance
from qorqut_operations.contracts import DomainError, canonical_bytes, canonical_hash
from qorqut_operations.storage.admission import InstallationRecoveryLock, RecoveryAdmission
from qorqut_operations.storage.database import Database
from qorqut_operations.storage.quiescence import KnownZeroWriters, QuiescenceProof, RecoveryQuiescer

from installed_instance import add_installation, write_format_2
from test_extension_tables import ROW

OLDER, CURRENT = str(UUID(int=1)), str(UUID(int=2))
AUTHORED = "files/Ł.txt"  # UTF-8 contains 0x81, undefined in CP1252.


def cp1252_default(*names):
    """Simulate only unqualified reads of these files, leaving explicit encodings and writes alone."""
    original = Path.read_text

    def read(path, encoding=None, *args, **kwargs):
        if path.name in names and encoding in (None, "locale"):
            encoding = "cp1252"
        return original(path, encoding, *args, **kwargs)

    return patch.object(Path, "read_text", read)


class BackupUTF8(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.paths = InstancePaths(self.folder / "José", {})
        self.paths.runtime.mkdir(mode=0o700, parents=True)
        self.paths.files.mkdir()
        self.source = self.paths.operations / AUTHORED
        self.db = Database(self.paths.database, assembly=host_assembly(ChangeFeed())).initialize_target()
        self.addCleanup(self.db.close)
        add_installation(self.paths, self.db)
        self.store = BackupStore(self.db, self.paths, extensions=NO_EXTENSIONS)

    def capture(self, store, generation, label, write=None):
        self.source.write_bytes(label.encode("utf-8"))
        with store.database.transaction() as uow:
            uow.repository("principals").insert(dict(id=generation, kind="human", display_name=label, active=1))
        lock = InstallationRecoveryLock(self.paths.locks / "recovery")
        # This isolated instance has no terminals, browser or running services.
        host = SimpleNamespace(inventory_and_freeze=lambda timeout: QuiescenceProof("host", "frozen"),
                               thaw=lambda: None)
        quiescer = RecoveryQuiescer(
            store.database, admission=RecoveryAdmission(installation_lock=lock), installation_lock=lock,
            host_writers=host, background=KnownZeroWriters("background"), signoffs=KnownZeroWriters("signoffs"),
            browser_writers=KnownZeroWriters("browser"))
        with quiescer.quiesce() as proof:
            return write(store, generation, proof) if write else store.create(generation, barrier=proof)

    def test_reopen_and_restore_before_and_after_extension_tables(self):
        commit = provision_context_repository(self.paths).revision
        older = self.capture(self.store, OLDER, "Café", write_format_2)
        self.assertEqual(self.store.verify(OLDER), older)
        self.db.close()
        make_one(self.paths, NO_EXTENSIONS, ROW["id"], ROW)
        assembly = host_assembly(ChangeFeed(), tables=recorded(self.paths.database))
        with closing(Database(self.paths.database, assembly=assembly).open_existing()) as db:
            with db.transaction() as uow:
                uow.repository("tablenote_items").insert(dict(id=CURRENT, label="Łódź"))
            with cp1252_default("generation.json"):
                current = self.capture(BackupStore(db, self.paths, extensions=NO_EXTENSIONS), CURRENT, "Łódź")
        self.source.write_bytes(b"later edit")
        reopened = self.enterContext(closing(Database(self.paths.database, assembly=assembly).open_existing()))
        store = BackupStore(reopened, self.paths, extensions=NO_EXTENSIONS)
        rows = [(OLDER, "Café"), (CURRENT, "Łódź")]
        for generation, saved, expected in ((OLDER, older, rows[:1]), (CURRENT, current, rows)):
            with self.subTest(generation=generation), cp1252_default("generation.json", "manifest.json"):
                self.check_restore(store, generation, saved, commit, expected)
        self.assertEqual(self.source.read_bytes(), b"later edit")

    def check_restore(self, store, generation, saved, commit, rows):
        directory = store.destination / generation
        snapshot = directory / "state.sqlite3"
        self.assertEqual(store.verify(generation), saved)
        version = 2 if generation == OLDER else 3
        self.assertEqual((saved["schema_version"], saved["complete"]), (version, version == 3))
        self.assertEqual(saved["source_root"], str(self.paths.operations))
        self.assertEqual(saved["context"]["source_repository"], str(self.paths.context))
        self.assertEqual(hashlib.sha256(snapshot.read_bytes()).hexdigest(), saved["database"]["checksum"])
        manifest = (directory / "authored/manifest.json").read_bytes()
        self.assertIn(AUTHORED.encode("utf-8"), manifest)
        self.assertEqual(canonical_hash(json.loads(manifest)), saved["authored"]["fingerprint"])
        target = self.folder / generation
        result = store.restore(generation, target)
        self.assertEqual(result["activation_root"], str(self.paths.operations))
        self.assertEqual(result["state"], "closed")
        self.assertEqual(result["context"]["published_commit"], commit)
        self.assertEqual(result["context"]["manifest_sha256"], saved["context"]["manifest_sha256"])
        # What is said of a generation and not written in it.
        said = {"complete"} if version == 3 else {"complete", "contents", "left_out", "not_recognised", "not_saved",
                                                  "working"}
        record = {key: value for key, value in saved.items() if key not in said}
        self.assertEqual((directory / "generation.json").read_bytes(), canonical_bytes(record) + b"\n")
        self.assertEqual((directory / "authored/manifest.json").read_bytes(), manifest)
        label = rows[-1][1]
        self.assertEqual((target / AUTHORED).read_bytes(), label.encode("utf-8"))
        self.assertEqual("tablenote_items" in result["record_counts"], generation == CURRENT)
        for path in (snapshot, result["database"]):
            with closing(snapshot_connection(path)) as conn:
                principals = conn.execute("SELECT id, display_name FROM principals ORDER BY id")
                self.assertEqual([tuple(row) for row in principals], rows)
                self.assertEqual(bool(recorded(conn)), generation == CURRENT)
                if generation == CURRENT:
                    self.assertEqual(conn.execute("SELECT label FROM tablenote_items").fetchone()[0], label)

    def test_corrupt_or_foreign_generation_is_still_invalid(self):
        provision_context_repository(self.paths)
        meta = self.capture(self.store, CURRENT, "Café")
        path = self.store.destination / CURRENT / "generation.json"
        original = path.read_bytes()
        for change in ({"source_root": str(self.paths.operations) + "/."}, {"generation_id": OLDER},
                       {"schema_version": 1}, {"context": {}},
                       {"database": {**meta["database"], "checksum": "0" * 64}}):
            with self.subTest(field=next(iter(change))):
                path.write_bytes(canonical_bytes({**meta, **change}) + b"\n")
                with self.assertRaises(DomainError) as raised:
                    self.store.verify(CURRENT)
                self.assertEqual(raised.exception.code, "invalid_backup")
        damaged = original.replace("José".encode("utf-8"), b"Jos\xe9")
        self.assertNotEqual(damaged, original)
        path.write_bytes(damaged)
        with cp1252_default(path.name), self.assertRaises(DomainError) as raised:
            self.store.verify(CURRENT)
        self.assertEqual(raised.exception.code, "invalid_backup")
        self.assertEqual(path.read_bytes(), damaged)

    def test_nightly_receipt_round_trip_and_refusals(self):
        job = NightlyMaintenance(self.db, self.paths, locks=None, extensions=NO_EXTENSIONS)
        state = dict(schema_version=1, generation_id=CURRENT, configuration=job.configuration(), versioning={})
        path = job.receipt_path(CURRENT)
        with cp1252_default(path.name):
            for change in ({"generation_id": OLDER}, {"schema_version": 2}):
                job.write_receipt(CURRENT, {**state, **change})
                with self.assertRaises(DomainError) as raised:
                    job.read_receipt(CURRENT)
                self.assertEqual(raised.exception.code, "invalid_backup")
            job.write_receipt(CURRENT, state)
            with self.subTest(encoding="utf-8"):
                self.assertEqual(job.read_receipt(CURRENT), state)
                self.assertEqual(path.read_bytes(), canonical_bytes(state) + b"\n")
            damaged = path.read_bytes().replace("José".encode("utf-8"), b"Jos\xe9")
            path.write_bytes(damaged)
            with self.assertRaises(UnicodeDecodeError):
                job.read_receipt(CURRENT)
            self.assertEqual(path.read_bytes(), damaged)

    def test_git_history_reads_the_utf8_authored_manifest(self):
        provision_context_repository(self.paths)
        meta = self.capture(self.store, CURRENT, "Café")
        directory = self.store.destination / CURRENT
        bundle = build_exports(directory / "state.sqlite3", self.paths)
        self.source.write_bytes(b"later edit")
        root = self.paths.operations

        def git(*args):
            return subprocess.check_output(["git", "-C", str(root), *args], stderr=subprocess.PIPE)

        git("init", "-b", "main", "--template=")
        git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
            "commit", "--no-gpg-sign", "--allow-empty", "-m", "Initial")
        head = git("rev-parse", "HEAD")
        control = SimpleNamespace(check=lambda: None, remaining_seconds=lambda: 60)
        with cp1252_default("manifest.json"):
            result = GitVersioner(root).version(directory, meta, bundle, {}, lambda: None, control)
            self.assertEqual(git("show", HISTORY_REF + ":" + AUTHORED), "Café".encode("utf-8"))
            self.assertEqual(git("rev-parse", HISTORY_REF).decode().strip(), result["commit"])
            self.assertEqual(git("rev-parse", "HEAD"), head)
            self.assertEqual(self.source.read_bytes(), b"later edit")
            (directory / "authored/manifest.json").write_bytes(b'{"projects":[],"source_root":"Jos\xe9"}')
            with self.assertRaises(UnicodeDecodeError):
                GitVersioner(root).version(directory, meta, bundle, {}, lambda: None, control)

    def test_git_history_follows_a_file_that_became_a_folder_and_back(self):
        provision_context_repository(self.paths)
        root = self.paths.operations
        subprocess.run(["git", "-C", str(root), "init", "-q", "-b", "main", "--template="], check=True)
        subprocess.run(["git", "-C", str(root), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                        "commit", "-q", "--no-gpg-sign", "--allow-empty", "-m", "Initial"], check=True)
        control = SimpleNamespace(check=lambda: None, remaining_seconds=lambda: 60)
        plan = self.paths.files / "plan"
        for number, name in enumerate(("plan", "plan/part.txt", "plan"), 10):
            with self.subTest(name=name, number=number):
                if plan.is_dir():
                    (plan / "part.txt").unlink()
                    plan.rmdir()
                elif plan.exists():
                    plan.unlink()
                (self.paths.files / name).parent.mkdir(exist_ok=True)
                (self.paths.files / name).write_bytes(b"made-up plan")
                generation = str(UUID(int=number))
                meta = self.capture(self.store, generation, "Label")
                directory = self.store.destination / generation
                GitVersioner(root).version(directory, meta, build_exports(directory / "state.sqlite3", self.paths), {},
                                           lambda: None, control)
                tracked = subprocess.check_output(["git", "-C", str(root), "ls-tree", "-r", "--name-only", HISTORY_REF],
                                                  text=True).splitlines()
                self.assertEqual([path for path in tracked if path.startswith("files/plan")], ["files/" + name])


if __name__ == "__main__":
    unittest.main()
