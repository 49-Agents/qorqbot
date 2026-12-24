"""Retiring content on a pre-Watcher instance and walking the retirement chain.

The instance is older than the Watcher role: its base binding (and the roles source the export carries) bound three roles.
Retiring content is a new plan, so its target binds the Watcher. The walk re-derives the retirement over the old base,
then the same walk after a fold (which keeps the retirement as the newest, fully folded node) and from the history cache.

Run from the repository root with the source directories on PYTHONPATH:
    python -m unittest discover -s qorqut-code/app/tests -p test_managed_retire_chain_content.py
"""
import json
import shutil
import unittest
from unittest import mock

from qorqut import extension_contract, extension_registry
from qorqut.agentic import installation, managed_ancestry, managed_fold, managed_journal, managed_plan
from qorqut.agentic import managed_update, managed_verified
from qorqut.agentic.installation import (REQUIRED_ROLES, STORED_REQUIRED_ROLES, initialize_installation,
                                         prepare_installation)
from qorqut.agentic.upgrade import read_binding, read_binding_bytes
from qorqut.instance_paths import InstancePaths
from qorqut.private_files import read_private_file
from qorqut_agentic.store import Store

from retire_chain_support import (ATTRIBUTION, CONTENT, components, content_packages, contract_extension, exported,
                                  roles_of, sign, temporary_root, without_watcher, write)


class ContentRetirement(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = temporary_root()
        cls.addClassCleanup(shutil.rmtree, cls.root, True)
        cls.base = cls.root / "export"
        exported(cls.base)
        old = cls.root / "old"
        shutil.copytree(cls.base, old)
        without_watcher(old)
        content_packages(old)
        sign(old, CONTENT)
        instance = cls.root / "instance"
        instance.mkdir(mode=0o700)
        cls.components = components(old)
        cls.paths = InstancePaths(instance, cls.components)
        with mock.patch.object(installation, "RETIRED", frozenset()), \
                mock.patch.object(installation, "REQUIRED_ROLES", STORED_REQUIRED_ROLES):
            initialize_installation(cls.paths, prepare_installation(str(old), ["content"]))
        cls.before, _ = read_binding(cls.paths)
        write(cls.paths.instance_root / "config" / "extensions.json", '{"extensions": []}\n')
        cls.extension = cls.paths.installed_extensions / "content"
        contract_extension(cls.extension)
        cls.leftover = (cls.paths.instance_root / "operations" / "agents" / "worker" / ".claude" / "skills"
                        / "bazarlyk-plugin-content-foundations" / "SKILL.md")
        write(cls.leftover, "An old-layout skill folder, outside the instruction layer.\n")
        cls.retirement = managed_plan.prepare(cls.paths, str(cls.base), retire_extensions=["content"])
        managed_update.apply(cls.paths, cls.retirement, attribution=ATTRIBUTION)
        cls.record, _ = read_binding(cls.paths)

    def test_the_retirement_is_a_new_plan_that_binds_the_watcher(self):
        self.assertEqual(roles_of(self.before["inventory"]), set(STORED_REQUIRED_ROLES))
        self.assertEqual(roles_of(self.retirement["target_inventory"]), set(REQUIRED_ROLES))
        self.assertEqual(self.record["selected_extensions"], [])
        self.assertEqual(self.retirement["extension_retire"], {"before": ["content"], "removed": ["content"]})
        self.assertNotIn("content", {source["id"] for source in self.record["inventory"]["sources"]})
        self.assertFalse([package for package in self.record["inventory"]["packages"]
                          if package["native"]["owner"] == "content"])

    def test_the_chain_walks_unfolded_then_folded_and_cached(self):
        managed_ancestry.verify(self.paths, self.record, read_binding_bytes(self.paths), layout_intents=[],
                                offline_read_only=True)
        evidence = managed_journal.discover(self.paths)
        self.assertEqual(list(evidence), [self.retirement["plan_digest"]])
        with Store(self.paths.agentic_runtime).lock(exclusive=True, timeout=10):
            folded = managed_fold.fold(self.paths, keep=0)
        self.assertEqual((folded["folded"], folded["nodes"]), (1, 1))
        fold = json.loads(read_private_file(managed_fold.location(self.paths), max_bytes=1024 * 1024))
        self.assertEqual([node["plan_digest"] for node in fold["nodes"]], [self.retirement["plan_digest"]])
        managed_ancestry.verify(self.paths, self.record, read_binding_bytes(self.paths), layout_intents=[])
        self.assertTrue(managed_verified.location(self.paths).is_file())

    def test_the_contract_extension_and_the_workspace_leftover_survive(self):
        self.assertEqual(extension_contract.load_manifest(self.extension).id, "content")
        self.assertEqual((self.extension / "README.md").read_text(), "The installed content extension.\n")
        self.assertIn("An old-layout skill folder", self.leftover.read_text())
        found = extension_registry.discover(self.paths, selected=(), app_version="1.8.0", platform="linux")
        self.assertIn("content", {item.id for item in found if not item.findings})


if __name__ == "__main__":
    unittest.main()
