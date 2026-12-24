"""The contract extension ``content`` installs and updates on an instance whose instruction selection never had content.

This is the real folder/registry path the service uses for a contract extension (``extension_registry.sync`` at start,
then the resolver's skill list): the folder is found under ``<instance>/extensions/content``, its plugin part is copied
into the agentic layer and its skill is materialized for the allowed agent. A higher version replaces it the same way.

Run from the repository root with the source directories on PYTHONPATH:
    python -m unittest discover -s qorqut-code/app/tests -p test_managed_retire_contract_fresh.py
"""
import json
from pathlib import Path
import sys
import tempfile
import unittest

from qorqut.agentic.upgrade import read_binding
from qorqut_operations.contracts import DomainError, Principal

from test_extension_runtime import RuntimeCase

FOLDER = Path(__file__).resolve().parent / "fixtures" / "extension-retire" / "content"
SKILL = "qorqut-plugin-content"
ATTRIBUTION = {"actor_id": "synthetic-install", "actor_kind": "human", "reason": "A synthetic contract install"}


class FreshContractInstall(RuntimeCase):
    FOLDER = FOLDER

    def _entry(self, runtime):
        with runtime.database.read() as uow:
            status = uow.connection.execute("SELECT status FROM extensions WHERE id = 'content'").fetchone()
        found = next(item for item in runtime.extension_registry.found if item.id == "content")
        return {"status": status["status"] if status else None, "version": found.manifest.version}

    def _skills(self, runtime):
        config = runtime.resolver.resolve_agent_config(Principal(self.created["agents"]["ordubashy"], "agent"),
                                                       include_preparation=False)
        return {item["name"] for item in config.to_dict()["skills"]}

    def _layer_skill(self, runtime):
        files = sorted((runtime.agentic_layer.root / "plugins" / "content").rglob("SKILL.md"))
        self.assertEqual(len(files), 1)
        return files[0].read_text()

    def test_a_fresh_install_and_an_update_materialize_the_contract_skill(self):
        runtime = self.start()
        entry = self._entry(runtime)
        self.assertEqual((entry["version"], entry["status"]), ("0.1.0", "ready"))
        self.assertIn(SKILL, self._skills(runtime))
        self.assertIn("revision one", self._layer_skill(runtime))
        self.assertEqual(read_binding(self.paths)[0]["selected_extensions"], [])
        runtime.stop()

        folder = self.paths.installed_extensions / "content"
        manifest = (folder / "extension.yaml").read_text().replace("version: 0.1.0", "version: 0.2.0")
        (folder / "extension.yaml").write_text(manifest)
        skill = (folder / "plugin" / "skills" / "content" / "SKILL.md").read_text().replace("revision one", "revision two")
        (folder / "plugin" / "skills" / "content" / "SKILL.md").write_text(skill)

        later = self.start()
        entry = self._entry(later)
        self.assertEqual((entry["version"], entry["status"]), ("0.2.0", "ready"))
        self.assertIn(SKILL, self._skills(later))
        self.assertIn("revision two", self._layer_skill(later))
        self.assertEqual(read_binding(self.paths)[0]["selected_extensions"], [])

    def test_extension_install_refuses_an_instruction_selection_id_after_retirement(self):
        """The format-1 installer changes the startup (instruction) selection, so ``content`` is refused there.

        It is not the contract extension's install path: a contract extension is its folder plus the registry sync at
        start, which never touches the instruction selection and is covered by the test above. Such an
        installation has ``<instance>/extensions/content`` and no content factory in ``config/extensions.json``.
        """
        from qorqut.bootstrap import extension_install
        config = self.paths.instance_root / "config"
        selection = config / "extensions.json"
        selection.write_text('{"extensions": []}\n')
        selection.chmod(0o600)
        modules = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(lambda: __import__("shutil").rmtree(modules, ignore_errors=True))
        package = modules / "qorqut_content"
        package.mkdir()
        (package / "__init__.py").write_text("")
        (package / "extension.py").write_text(
            "from qorqut.extensions import Extension\n\n\nclass Content(Extension):\n    id = \"content\"\n\n\ndef create(config=None):\n    return Content()\n")
        sys.path.insert(0, str(modules))
        self.addCleanup(sys.path.remove, str(modules))
        with self.assertRaises(DomainError) as caught:
            extension_install.install(self.paths, str(self.export),
                                      {"factory": "qorqut_content.extension:create", "config": {}},
                                      bundle_sha256="a" * 64)
        self.assertEqual(caught.exception.code, "invalid_plan")
        self.assertIn("Retired extension selection cannot be newly selected", caught.exception.message)


if __name__ == "__main__":
    unittest.main()
