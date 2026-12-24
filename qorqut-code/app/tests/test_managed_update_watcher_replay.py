"""Replaying retained instruction updates across the new Watcher role: an old node without it, a newer one with it.

The instance is older than the Watcher role (base binding and roles source bind three roles). Its first retained update
is built by an old plan too, so that node's target binds three roles; the second retained update is a newer plan,
so its target binds the Watcher. The chain walk re-derives both nodes over the old base, then folds the older one and
walks again, with the newer node still unfolded.

Run from the repository root with the source directories on PYTHONPATH:
    python -m unittest discover -s qorqut-code/app/tests -p test_managed_update_watcher_replay.py
"""
import json
import shutil
import unittest
from unittest import mock

from qorqut.agentic import installation, managed_ancestry, managed_fold, managed_intent, managed_journal, managed_plan
from qorqut.agentic import managed_update, managed_verified
from qorqut.agentic.installation import (REQUIRED_ROLES, STORED_REQUIRED_ROLES, initialize_installation,
                                         prepare_installation)
from qorqut.agentic.support import digest
from qorqut.agentic.upgrade import history_directory, history_snapshot, read_binding, read_binding_bytes
from qorqut.instance_paths import InstancePaths
from qorqut.private_files import read_private_file
from qorqut_agentic.store import Store

from retire_chain_support import (ATTRIBUTION, CONTENT, components, content_packages, exported, roles_of, sign,
                                  temporary_root, without_watcher, write)


class WatcherReplay(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = temporary_root()
        cls.addClassCleanup(shutil.rmtree, cls.root, True)
        cls.base = cls.root / "export"
        exported(cls.base)
        # The old export: no Watcher role, content still supplied.
        old = cls.root / "old"
        shutil.copytree(cls.base, old)
        without_watcher(old)
        content_packages(old)
        sign(old, CONTENT)
        # A content revision on that old export: the first retained update, built without the Watcher role.
        cls.old_update = cls.root / "old-update"
        shutil.copytree(old, cls.old_update)
        write(cls.old_update / "extensions" / "qorqut-content" / "experiences" / "case-studies" / "one.md",
              "A synthetic case study, revised.\n")
        sign(cls.old_update, ())
        # The newer export: Watcher role, content still supplied, and one content revision.
        cls.dev = cls.root / "dev"
        shutil.copytree(cls.base, cls.dev)
        content_packages(cls.dev)
        write(cls.dev / "extensions" / "qorqut-content" / "experiences" / "case-studies" / "one.md",
              "A synthetic case study, from the dev export.\n")
        sign(cls.dev, CONTENT)
        instance = cls.root / "instance"
        instance.mkdir(mode=0o700)
        cls.paths = InstancePaths(instance, components(old))
        with mock.patch.object(installation, "RETIRED", frozenset()), \
                mock.patch.object(installation, "REQUIRED_ROLES", STORED_REQUIRED_ROLES):
            initialize_installation(cls.paths, prepare_installation(str(old), ["content"]))
        cls.before, _ = read_binding(cls.paths)
        # The first retained update: the old build, so its target binds three roles.
        with mock.patch.object(installation, "REQUIRED_ROLES", STORED_REQUIRED_ROLES):
            cls.older = managed_plan.prepare(cls.paths, str(cls.old_update))
            managed_update.apply(cls.paths, cls.older, attribution=ATTRIBUTION)
        # The second retained update: a newer plan, so its target binds the Watcher.
        cls.newer = managed_plan.prepare(cls.paths, str(cls.dev))
        managed_update.apply(cls.paths, cls.newer, attribution=ATTRIBUTION)
        cls.record, _ = read_binding(cls.paths)

    def test_the_old_node_keeps_three_roles_and_the_new_one_binds_the_watcher(self):
        for inventory in (self.before["inventory"], self.older["target_inventory"]):
            self.assertEqual(roles_of(inventory), set(STORED_REQUIRED_ROLES))
        self.assertEqual(roles_of(self.newer["target_inventory"]), set(REQUIRED_ROLES))
        for inventory in (self.older["target_inventory"], self.newer["target_inventory"]):
            self.assertIn("content", {source["id"] for source in inventory["sources"]})

    def test_the_chain_walks_unfolded_then_after_a_fold(self):
        # The fold below proves the unfolded chain offline before it folds; this walk then reads that proof's cache.
        managed_ancestry.verify(self.paths, self.record, read_binding_bytes(self.paths), layout_intents=[])
        evidence = managed_journal.discover(self.paths)
        self.assertEqual(len(evidence), 2)
        plans = {}
        for key, item in evidence.items():
            intent = json.loads(read_private_file(item["intent"], max_bytes=64 * 1024 * 1024))
            plans[key] = intent["plan"]
        self.assertEqual(roles_of(plans[self.older["plan_digest"]]["target_inventory"]), set(STORED_REQUIRED_ROLES))
        self.assertEqual(roles_of(plans[self.newer["plan_digest"]]["target_inventory"]), set(REQUIRED_ROLES))
        with Store(self.paths.agentic_runtime).lock(exclusive=True, timeout=10):
            folded = managed_fold.fold(self.paths, keep=1)
        self.assertEqual((folded["folded"], folded["nodes"]), (1, 1))
        fold = json.loads(read_private_file(managed_fold.location(self.paths), max_bytes=1024 * 1024))
        self.assertEqual([node["plan_digest"] for node in fold["nodes"]], [self.older["plan_digest"]])
        self.assertNotIn(self.newer["plan_digest"], managed_fold.folded(self.paths))
        managed_ancestry.verify(self.paths, self.record, read_binding_bytes(self.paths), layout_intents=[])
        self.assertTrue(managed_verified.location(self.paths).is_file())

    def test_a_hand_made_shrink_without_the_retirement_field_is_refused(self):
        evidence = managed_journal.discover(self.paths)
        item = next(value for key, value in evidence.items() if key == self.newer["plan_digest"])
        intent = json.loads(read_private_file(item["intent"], max_bytes=64 * 1024 * 1024))
        plan = intent["plan"]
        plan["selected_extensions"] = []
        plan["plan_digest"] = managed_plan.plan_digest(plan)
        directory = history_directory(self.paths)
        plan["evidence"] = {"intent": str(directory / ("managed-intent-" + plan["plan_digest"] + ".json")),
                            "journal": str(directory / ("managed-journal-" + plan["plan_digest"] + ".json"))}
        intent["receipt_sha256"] = digest({key: value for key, value in intent.items() if key != "receipt_sha256"})
        prior_raw = read_private_file(history_snapshot(self.paths, intent["prior_binding_sha256"]),
                                      max_bytes=96 * 1024 * 1024)
        with self.assertRaises(ValueError) as caught:
            managed_intent._validate(self.paths, intent, prior_raw, json.loads(prior_raw))
        self.assertIn("exact removal", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
