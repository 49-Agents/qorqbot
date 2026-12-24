"""The contract extension ``content`` installs and updates after the instruction selection retired content.

The instance was made with the old add-on (its instruction selection recorded content), then content was retired. A
contract extension is not the instruction selection: its folder is found under ``<instance>/extensions/content`` and the
registry sync at start copies its plugin part into the agentic layer and materializes its skill; the retirement never refuses it.
A higher version replaces the same way, and the instruction selection stays empty throughout.

Run from the repository root with the source directories on PYTHONPATH:
    python -m unittest discover -s qorqut-code/app/tests -p test_managed_retire_contract_retired.py
"""
from pathlib import Path
import shutil
import unittest
from unittest import mock

import no_real_clients  # noqa: F401 - before every product import
from qorqut.agentic import installation, managed_plan, managed_update
from qorqut.agentic.installation import STORED_REQUIRED_ROLES
from qorqut.agentic.upgrade import read_binding
from qorqut_operations.contracts import Principal

from retire_chain_support import (ATTRIBUTION, CONTENT, REPOSITORY, content_packages, exported, sign,
                                  temporary_root)

FOLDER = Path(__file__).resolve().parent / "fixtures" / "extension-retire" / "content"
SKILL = "qorqut-plugin-content"


class RetiredContractInstall(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = temporary_root()
        cls.addClassCleanup(shutil.rmtree, cls.root, True)
        cls.base = cls.root / "export"
        commit = exported(cls.base)
        source_export = cls.root / "old-source"
        shutil.copytree(cls.base, source_export)
        content_packages(source_export)
        sign(source_export, CONTENT)
        old = cls.root / "old"
        instance = cls.root / "instance"
        from instance_template import seeded_instance
        with mock.patch.object(installation, "RETIRED", frozenset()), \
                mock.patch.object(installation, "REQUIRED_ROLES", STORED_REQUIRED_ROLES):
            cls.paths, cls.created = seeded_instance(
                instance, old, repository=REPOSITORY, commit=commit, selected_extensions=["content"],
                source_export=source_export, seed_variant=("retired-content-contract",))
        cls.retirement = managed_plan.prepare(cls.paths, str(cls.base), retire_extensions=["content"])
        managed_update.apply(cls.paths, cls.retirement, attribution=ATTRIBUTION)
        shutil.copytree(FOLDER, cls.paths.installed_extensions / "content")

    def start(self):
        from qorqut.service.runtime import build_runtime
        runtime = build_runtime(self.export, paths=self.paths, make_tables=True)
        runtime.start()
        self.addCleanup(runtime.stop)
        return runtime

    @property
    def export(self):
        return self.root / "old"

    def entry(self, runtime):
        with runtime.database.read() as uow:
            status = uow.connection.execute("SELECT status FROM extensions WHERE id = 'content'").fetchone()
        found = next(item for item in runtime.extension_registry.found if item.id == "content")
        return {"status": status["status"] if status else None, "version": found.manifest.version}

    def skills(self, runtime):
        config = runtime.resolver.resolve_agent_config(Principal(self.created["agents"]["ordubashy"], "agent"),
                                                       include_preparation=False)
        return {item["name"] for item in config.to_dict()["skills"]}

    def layer_skill(self, runtime):
        files = sorted((runtime.agentic_layer.root / "plugins" / "content").rglob("SKILL.md"))
        self.assertEqual(len(files), 1)
        return files[0].read_text()

    def test_the_contract_extension_installs_and_updates_after_the_retirement(self):
        self.assertEqual(read_binding(self.paths)[0]["selected_extensions"], [])
        runtime = self.start()
        self.assertEqual(self.entry(runtime), {"status": "ready", "version": "0.1.0"})
        self.assertIn(SKILL, self.skills(runtime))
        self.assertIn("revision one", self.layer_skill(runtime))
        self.assertEqual(read_binding(self.paths)[0]["selected_extensions"], [])
        runtime.stop()

        folder = self.paths.installed_extensions / "content"
        manifest = (folder / "extension.yaml").read_text().replace("version: 0.1.0", "version: 0.2.0")
        (folder / "extension.yaml").write_text(manifest)
        skill = folder / "plugin" / "skills" / "content" / "SKILL.md"
        skill.write_text(skill.read_text().replace("revision one", "revision two"))

        later = self.start()
        self.assertEqual(self.entry(later), {"status": "ready", "version": "0.2.0"})
        self.assertIn(SKILL, self.skills(later))
        self.assertIn("revision two", self.layer_skill(later))
        self.assertEqual(read_binding(self.paths)[0]["selected_extensions"], [])
        later.stop()


if __name__ == "__main__":
    unittest.main()
