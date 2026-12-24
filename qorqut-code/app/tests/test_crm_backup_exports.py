"""CRM memberships in operational exports, private backups and local nightly history."""

from contextlib import closing
import hashlib
import io
import json
from pathlib import Path, PureWindowsPath
import sqlite3
import subprocess
import tarfile
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import UUID

from qorqut.bootstrap.context_repository import provision_context_repository
from qorqut.composition.assembly import host_assembly
from qorqut.extensions import ExtensionSet
from qorqut.instance_paths import InstancePaths
from qorqut.service.changes import ChangeFeed
from qorqut.storage import installation_parts
from qorqut.storage.exports import (GLOBAL_TABLES, PROJECT_TABLES, PROJECTION_NOTICE, build_exports,
                                    export_rows, snapshot_connection)
from qorqut.storage.versioning import HISTORY_REF, NightlyMaintenance, public_path
from qorqut_operations.contracts import DomainError, canonical_bytes, canonical_hash
from qorqut_operations.storage.admission import InstallationRecoveryLock, RecoveryAdmission
from qorqut_operations.storage.database import Database
from qorqut_operations.storage.files import RegisteredFileTarget
from qorqut_operations.storage.locks import LockPaths
from qorqut_operations.storage.quiescence import KnownZeroWriters, QuiescenceProof, RecoveryQuiescer

from installed_instance import add_installation


def uid(number):
    return str(UUID(int=number))


OWNER, AGENT, GENERATION = uid(1), uid(2), uid(3)
STAMP = "2026-11-17T10:00:00Z"
PROJECTS = {uid(5): "orchard", uid(6): "grove"}
SCOPES = {None: "exports", **{key: f"projects/{slug}/exports" for key, slug in PROJECTS.items()}}
AUTHORED = "projects/orchard/README.md"
PRIVATE_BODY = "private synthetic message"


class CRMBackupExports(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.paths = InstancePaths(self.root / "instance", {})
        self.paths.runtime.mkdir(mode=0o700, parents=True)
        extensions = ExtensionSet(())
        self.db = Database(self.paths.database, assembly=host_assembly(ChangeFeed(), extensions))
        self.addCleanup(self.db.close)
        self.db.initialize_target()
        add_installation(self.paths, self.db)
        locks = LockPaths.under(self.paths.locks)
        self.nightly = NightlyMaintenance(self.db, self.paths, locks=locks, extensions=extensions,
                                          git_enabled=True, clock=lambda: STAMP)
        self.store = self.nightly.backups

    def create_projects(self):
        with self.db.transaction() as uow:
            for project, slug in PROJECTS.items():
                uow.repository("projects").insert(dict(id=project, name=slug.title(), slug=slug, workspace=slug))
                (self.paths.operations / "projects" / slug).mkdir(parents=True)
        (self.paths.operations / AUTHORED).write_bytes(b"Orchard notes\n")

    def populate(self):
        self.create_projects()
        rows = {}
        with self.db.transaction() as uow:
            uow.repository("principals").insert(dict(id=OWNER, kind="human", display_name="Owner", active=1))
            uow.repository("installation").insert(dict(id="service", installation_id=uid(4), owner_principal_id=OWNER))
            uow.repository("principals").insert(dict(id=AGENT, kind="agent", display_name="Worker", active=1))
            self.profile = uow.repository("agent_profiles").insert(dict(
                agent_id=AGENT, principal_id=AGENT, name="Worker", workspace=f"agents/{AGENT}",
                profile_json={"status": "active", "scope": {"kind": "ecosystem"}, "role": {"id": "global-worker"}}))
            for i, scope in enumerate(SCOPES):
                uow.repository("data_tables", project_id=scope).insert(dict(
                    id=uid(10 + i), title="Accounts", table_kind="crm", created_by=OWNER,
                    columns_json=[{"id": "note", "name": "Note", "type": "text"},
                                  {"id": "name", "name": "Name", "type": "text", "record_field": "title"}],
                    crm_config_json={"stages": [{"id": "lead", "name": "Lead"}]}))
                uow.repository("tasks", project_id=scope).insert(dict(
                    id=uid(29 - i), title="Referenced task", status="open", created_by=OWNER))
                uow.repository("crm_activity_events", project_id=scope).insert(dict(
                    id=uid(30 + i), task_id=uid(29 - i), event_key=uid(40 + i), kind="message", summary="Message",
                    body=PRIVATE_BODY, occurred_at=STAMP, recorded_at=STAMP, recorded_by=OWNER,
                    source_json={}, content_hash=canonical_hash(PRIVATE_BODY)))
            for i, scope in enumerate(SCOPES):
                # Insertion order, position and task ID all run opposite to membership ID.
                rows[scope] = []
                for j, reference in enumerate(SCOPES):
                    rows[scope].append(dict(
                        project_id=scope, id=uid(50 + 10 * i + j), table_id=uid(10 + i), record_task_id=uid(29 - j),
                        record_project_id=reference, record_namespace=f"project:{reference}" if reference else "global",
                        position=len(SCOPES) - 1 - j, stage_id="lead", cells_json={"note": f"Café {i}/{j}"},
                        removed=int(i == j), revision=2, created_by=OWNER, updated_by=OWNER,
                        created_at=STAMP, updated_at=STAMP))
                for row in reversed(rows[scope]):
                    uow.repository("crm_entries", project_id=scope).insert(row)
        return rows

    def capture(self):
        self.context_commit = provision_context_repository(self.paths).revision
        lock = InstallationRecoveryLock(self.nightly.locks.recovery)
        # No terminals or services belong to this isolated instance.
        host = SimpleNamespace(inventory_and_freeze=lambda timeout: QuiescenceProof("host", "frozen"),
                               thaw=lambda: None)
        quiescer = RecoveryQuiescer(
            self.db, admission=RecoveryAdmission(installation_lock=lock), installation_lock=lock, host_writers=host,
            background=KnownZeroWriters("background"), signoffs=KnownZeroWriters("signoffs"),
            browser_writers=KnownZeroWriters("browser"))
        with quiescer.quiesce() as proof:
            metadata = self.store.create(GENERATION, barrier=proof)
        self.assertEqual(self.store.verify(GENERATION), metadata)
        self.saved = self.store.destination / GENERATION
        return metadata

    def check_exports(self, snapshot, expected):
        bundle = build_exports(snapshot, self.paths)
        self.assertEqual(build_exports(snapshot, self.paths), bundle)
        hashes = {name: hashlib.sha256(body).hexdigest() for name, body in bundle.files.items()
                  if not name.endswith("/manifest.json")}
        self.assertEqual(bundle.fingerprint, canonical_hash(hashes))
        self.assertEqual(bundle.counts.keys(), hashes.keys())
        for scope, rows in expected.items():
            directory = SCOPES[scope]
            name = directory + "/crm_entries.json"
            data = dict(schema_version=1, generated=True, authority="sqlite", notice=PROJECTION_NOTICE,
                        scope=scope or "global", table="crm_entries", records=rows)
            self.assertEqual(bundle.files[name], canonical_bytes(data) + b"\n")
            self.assertEqual(bundle.counts[name], len(rows))
            manifest = json.loads(bundle.files[directory + "/manifest.json"])
            tables = (*GLOBAL_TABLES, "principals", "artifacts") if scope is None else PROJECT_TABLES
            files = {f"{table}.json": f"{directory}/{table}.json" for table in (*tables, "projects")}
            self.assertEqual(manifest["content_hashes"], {key: hashes[path] for key, path in files.items()})
            self.assertEqual(manifest["record_counts"], {key: len(json.loads(bundle.files[path])["records"])
                                                        for key, path in files.items()})
            for key, path in files.items():
                self.assertEqual(bundle.counts[path], manifest["record_counts"][key])
        for name, body in bundle.files.items():
            self.assertNotIn("crm_activity_events", name)
            self.assertNotIn(PRIVATE_BODY.encode(), body)
        return bundle

    def test_empty_host_and_empty_projects_have_membership_files(self):
        self.capture()
        self.check_exports(self.saved / "state.sqlite3", {None: []})
        self.create_projects()
        snapshot = self.root / "project.sqlite3"
        self.db.backup(snapshot)
        self.check_exports(snapshot, {scope: [] for scope in SCOPES})

    def test_memberships_keep_the_table_scope_task_reference_and_local_cells_even_when_removed(self):
        expected = self.populate()
        snapshot = self.root / "snapshot.sqlite3"
        self.db.backup(snapshot)
        self.check_exports(snapshot, expected)
        with closing(snapshot_connection(snapshot)) as connection:
            # A membership query must work without reading the target Task or private activity.
            def authorize(action, table, column, db, source):
                if action == sqlite3.SQLITE_READ and table in {"tasks", "crm_activity_events"}:
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK

            connection.set_authorizer(authorize)
            for scope, rows in expected.items():
                self.assertEqual(export_rows(connection, "crm_entries", scope), rows)
            with self.assertRaises(ValueError):
                export_rows(connection, "crm_activity_events")

    def test_profiles_stay_global_and_every_project_query_has_an_owned_scope(self):
        expected = self.populate()
        snapshot = self.root / "snapshot.sqlite3"
        self.db.backup(snapshot)
        bundle = self.check_exports(snapshot, expected)
        profile = json.loads(bundle.files["exports/agent_profiles.json"])
        self.assertEqual((profile["scope"], profile["records"]), ("global", [self.profile]))
        for name in PROJECT_TABLES:
            self.assertEqual(self.db.assembly.tables[name].scope_column, "project_id", name)
        with closing(snapshot_connection(snapshot)) as connection:
            for project in PROJECTS:
                directory = SCOPES[project]
                self.assertNotIn(directory + "/agent_profiles.json", bundle.files)
                manifest = json.loads(bundle.files[directory + "/manifest.json"])
                self.assertNotIn("agent_profiles.json", manifest["record_counts"])
                self.assertNotIn("agent_profiles.json", manifest["content_hashes"])
                with self.assertRaises(ValueError):
                    export_rows(connection, "agent_profiles", project)

    def test_manifest_keys_use_forward_slashes_even_with_windows_relative_paths(self):
        self.populate()
        snapshot = self.root / "snapshot.sqlite3"
        self.db.backup(snapshot)
        native = build_exports(snapshot, self.paths)

        def windows_keys(name):
            # Simulate only the bundle's relative names. SQLite still uses the host filesystem.
            return PureWindowsPath(name) if not Path(name).is_absolute() else Path(name)

        with patch("qorqut.storage.exports.Path", windows_keys):
            simulated = build_exports(snapshot, self.paths)
        self.assertEqual(simulated.counts, native.counts)
        self.assertEqual(simulated.fingerprint, native.fingerprint)
        self.assertEqual({key for key in simulated.files if key.endswith("/manifest.json")},
                         {f"{directory}/manifest.json" for directory in SCOPES.values()})
        self.assertEqual(simulated.files, native.files)

        root = self.paths.operations
        projects = [{"root": f"projects/{slug}"} for slug in PROJECTS.values()]
        for name in simulated.files:
            self.assertEqual(RegisteredFileTarget(root, name).resolve(), root / name)
            self.assertTrue(public_path(name, projects), name)
        for name in (r"projects\orchard\exports/manifest.json", "exports/../manifest.json"):
            with self.assertRaises(DomainError) as raised:
                RegisteredFileTarget(root, name).resolve()
            self.assertEqual(raised.exception.code, "validation_error")
            self.assertFalse(public_path(name, projects))

    def test_verified_backup_restores_both_private_tables_authored_files_and_context(self):
        expected = self.populate()
        metadata = self.capture()
        snapshot = self.saved / "state.sqlite3"
        bundle = self.check_exports(snapshot, expected)
        self.assertEqual(metadata["exports"], dict(schema_version=1, fingerprint=bundle.fingerprint,
                                                  record_counts=bundle.counts))
        destination = self.root / "rehearsal"
        restored = self.store.restore(GENERATION, destination)
        self.assertEqual(restored["state"], "closed")
        self.assertEqual(restored["context"]["published_commit"], self.context_commit)
        self.assertEqual((destination / AUTHORED).read_bytes(), b"Orchard notes\n")
        self.assertFalse((destination / ".runtime/restore-incomplete.json").exists())
        with self.db.read() as source:
            for table, key, count in (("crm_entries", "id", 9), ("crm_activity_events", "id", 3),
                                      ("agent_profiles", "agent_id", 1)):
                query = f"SELECT * FROM {table} ORDER BY {key}"
                records = source.connection.execute(query).fetchall()
                self.assertEqual(len(records), count)
                for path in (snapshot, restored["database"]):
                    with closing(snapshot_connection(path)) as connection:
                        self.assertEqual(connection.execute(query).fetchall(), records)

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.paths.operations), *args], stderr=subprocess.PIPE)

    def test_nightly_checks_the_saved_fingerprint_before_publication_and_replays_the_receipt(self):
        rows = self.populate()
        metadata = self.capture()
        bundle = self.check_exports(self.saved / "state.sqlite3", rows)
        self.git("init", "-b", "main", "--template=")
        # A prior commit and the working tree can still have a former project export.
        old_name = "projects/orchard/exports/agent_profiles.json"
        old = self.paths.operations / old_name
        old.parent.mkdir()
        old.write_bytes(b'{"records":["earlier project profile"]}\n')
        earlier = self.paths.operations / "projects/grove/hq/exports/agent_profiles.json"
        earlier.parent.mkdir(parents=True)
        earlier.write_bytes(b"earlier layout")
        self.git("add", old_name)
        self.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                 "commit", "--no-gpg-sign", "-m", "Prior projection")
        previous = self.git("rev-parse", "HEAD").decode().strip()
        historical = self.git("show", previous + ":" + old_name)
        control = SimpleNamespace(project_id=None, job={"id": GENERATION}, check=lambda: None,
                                  remaining_seconds=lambda: 60)
        manifest = self.saved / "generation.json"
        original = manifest.read_bytes()
        changed = json.loads(original)
        changed["exports"]["fingerprint"] = "0" * 64
        try:
            manifest.write_bytes(canonical_bytes(changed) + b"\n")
            with self.assertRaises(DomainError) as raised:
                self.nightly.run(control, {})
            self.assertEqual(raised.exception.code, "invalid_backup")
            self.assertNotIn("result", self.nightly.read_receipt(GENERATION))
            for name in bundle.files:
                self.assertFalse((self.paths.operations / name).exists())
            self.assertEqual(old.read_bytes(), historical)
            self.assertEqual(earlier.read_bytes(), b"earlier layout")
            self.assertEqual(self.git("for-each-ref", HISTORY_REF), b"")
        finally:
            manifest.write_bytes(original)

        # Change a live membership between capture and publication. Only the sealed bytes should appear.
        entry = rows[None][1]
        with self.db.transaction() as uow:
            uow.repository("crm_entries", project_id=None).update(
                entry["id"], {"cells_json": {"note": "later edit"}}, expected_revision=entry["revision"])
        result = self.nightly.run(control, {}).data
        commit = self.git("rev-parse", HISTORY_REF).decode().strip()
        self.assertEqual(result, {
            "generation": GENERATION, "checksum": metadata["database"]["checksum"],
            "exports": {"fingerprint": bundle.fingerprint, "record_counts": bundle.counts},
            "versioning": {"enabled": True, "ref": HISTORY_REF, "commit": commit, "changed": True},
            "retention": {"daily": 7, "weekly": 4, "removed": []},
            "complete": True, "left_out": installation_parts.left_out(), "not_recognised": [], "not_saved": [], "working": []})
        for name, body in bundle.files.items():
            self.assertEqual((self.paths.operations / name).read_bytes(), body)
        self.assertEqual(old.read_bytes(), historical)
        self.assertEqual(self.git("show", commit + "^:" + old_name), historical)
        self.assertEqual(self.git("rev-parse", "HEAD").decode().strip(), previous)
        with tarfile.open(fileobj=io.BytesIO(self.git("archive", commit))) as archive:
            files = {item.name: archive.extractfile(item).read() for item in archive if item.isfile()}
        self.assertEqual(files, {**bundle.files, AUTHORED: b"Orchard notes\n"})

        receipt = self.nightly.receipt_path(GENERATION)
        completed = receipt.read_bytes()
        self.assertEqual(json.loads(completed)["result"], result)
        control.check = lambda: self.fail("A completed receipt should return before running maintenance again")
        self.assertEqual(self.nightly.run(control, {}).data, result)
        self.assertEqual(receipt.read_bytes(), completed)
        self.assertEqual(old.read_bytes(), historical)
        self.assertEqual(earlier.read_bytes(), b"earlier layout")


if __name__ == "__main__":
    unittest.main()
