"""Retiring paper on a pre-Watcher instance and walking the retirement chain.

The instance's base binding and roles source predate the Watcher role; the retirement is a new plan, so its target binds
the Watcher. The walk re-derives the retirement over the old base, then folds it (the retirement is the newest, fully
folded node) and walks the folded chain from the history cache.

Run from the repository root with the source directories on PYTHONPATH:
    python -m unittest discover -s qorqut-code/app/tests -p test_managed_retire_chain_paper.py
"""
import json
import shutil
import unittest
from unittest import mock

from qorqut.agentic import installation, managed_ancestry, managed_fold, managed_journal, managed_plan
from qorqut.agentic import managed_update, managed_verified
from qorqut.agentic.installation import (REQUIRED_ROLES, STORED_REQUIRED_ROLES, initialize_installation,
                                         prepare_installation)
from qorqut.agentic.upgrade import read_binding, read_binding_bytes
from qorqut.instance_paths import InstancePaths
from qorqut.private_files import read_private_file
from qorqut_agentic.store import Store

from retire_chain_support import (ATTRIBUTION, PAPER, components, exported, paper_packages, roles_of, sign,
                                  temporary_root, without_watcher)


class PaperRetirement(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = temporary_root()
        cls.addClassCleanup(shutil.rmtree, cls.root, True)
        cls.base = cls.root / "export"
        exported(cls.base)
        old = cls.root / "old"
        shutil.copytree(cls.base, old)
        without_watcher(old)
        paper_packages(old)
        sign(old, PAPER)
        instance = cls.root / "instance"
        instance.mkdir(mode=0o700)
        cls.paths = InstancePaths(instance, components(old))
        with mock.patch.object(installation, "RETIRED", frozenset()), \
                mock.patch.object(installation, "REQUIRED_ROLES", STORED_REQUIRED_ROLES):
            initialize_installation(cls.paths, prepare_installation(str(old), ["paper"]))
        cls.before, _ = read_binding(cls.paths)
        cls.retirement = managed_plan.prepare(cls.paths, str(cls.base), retire_extensions=["paper"])
        managed_update.apply(cls.paths, cls.retirement, attribution=ATTRIBUTION)
        cls.record, _ = read_binding(cls.paths)

    def test_the_retirement_is_a_new_plan_that_binds_the_watcher(self):
        self.assertEqual(roles_of(self.before["inventory"]), set(STORED_REQUIRED_ROLES))
        self.assertEqual(roles_of(self.retirement["target_inventory"]), set(REQUIRED_ROLES))
        self.assertEqual(self.record["selected_extensions"], [])
        self.assertEqual(self.retirement["extension_retire"], {"before": ["paper"], "removed": ["paper"]})
        self.assertNotIn("paper", {source["id"] for source in self.record["inventory"]["sources"]})
        self.assertFalse([package for package in self.record["inventory"]["packages"]
                          if package["native"]["owner"] == "paper"])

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


if __name__ == "__main__":
    unittest.main()
