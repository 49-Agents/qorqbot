"""Applying a publication refuses a changed file and a changed digest. ``validate_targets`` checks nothing: ``apply`` does."""
import hashlib
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

from qorqut.catalog.operations import CatalogOperations
from qorqut.composition.assembly import host_assembly
from qorqut.service.changes import ChangeFeed
from qorqut_operations.contracts import DomainError, PreparedChange, ResourceRef
from qorqut_operations.storage.database import Database
from qorqut_operations.storage.files import file_values

from db_template import initialize_target

CONTENT, DIGEST = b"Made-up brief.\n", "sha256:" + "a" * 64


class PublicationChecksTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.database = initialize_target(Database(self.root / "operations.sqlite", assembly=host_assembly(ChangeFeed())))
        self.addCleanup(self.database.close)
        self.publisher = CatalogOperations(SimpleNamespace(root=self.root), sources={})
        file = ResourceRef("artifact_files", json.dumps(["role", "demo", "1.0.0", DIGEST, "brief.md"]), namespace="global")
        self.target = self.publisher.resolve_file_target(file).resolve()
        self.target.parent.mkdir(parents=True)
        self.target.write_bytes(CONTENT)
        self.values = {"kind": "role", "artifact_id": "demo", "version": "1.0.0", "digest": DIGEST,
                       "manifest_schema_version": 1, "stored_path": str(self.target.parent), "metadata_json": {}}
        record = ResourceRef("artifacts", json.dumps(["role", "demo", "1.0.0"]), namespace="global")
        self.plan = SimpleNamespace(changes=(
            PreparedChange("file", file, "write", file_values(CONTENT, before_hash=None)),
            PreparedChange("record", record, "publish", self.values)))

    def apply(self):
        with self.database.transaction() as uow:
            return self.publisher.apply(None, self.plan, uow)

    def digests(self):
        with self.database.read() as uow:
            return [row[0] for row in uow.connection.execute("SELECT digest FROM artifacts")]

    def test_the_exact_files_and_digest_are_published(self):
        self.assertTrue(self.apply()["published"])
        self.assertTrue(self.apply()["published"])              # the same version with the same digest stays as it is
        self.assertEqual(self.digests(), [DIGEST])

    def test_a_changed_file_is_refused(self):
        self.target.write_bytes(CONTENT + b"changed")
        with self.assertRaises(DomainError) as refused:
            self.apply()
        self.assertEqual(refused.exception.code, "artifact_conflict")
        self.assertEqual(self.digests(), [])

    def test_a_changed_digest_is_refused(self):
        other = "sha256:" + hashlib.sha256(b"other").hexdigest()
        with self.database.transaction() as uow:
            uow.repository("artifacts").insert({**self.values, "digest": other})
        with self.assertRaises(DomainError) as refused:
            self.apply()
        self.assertEqual(refused.exception.code, "immutable_artifact")
        self.assertEqual(self.digests(), [other])


if __name__ == "__main__":
    unittest.main()
