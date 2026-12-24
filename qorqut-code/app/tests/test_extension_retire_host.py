"""The retirement preconditions and the per-agent skill listing of ``qorqut.bootstrap.extension_retire``.

These use small temporary instances: the old add-on selection file, the extension folder, stored agent profiles, the
installation configuration and the active package-sources file. No agentic layer is opened, so each check is the real
one with only the paths it reads. The skill listing is fed the two inventories a retirement plan carries.

Run from the repository root with the source directories on PYTHONPATH:
    python -m unittest discover -s qorqut-code/app/tests -p test_extension_retire_host.py
"""
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import types
import unittest

from qorqut import extension_contract
from qorqut.agentic import installation
from qorqut.agentic.inventory import SOURCE_IDS
from qorqut.agentic.installation import OPTIONAL, SOURCES
from qorqut.agentic.upgrade import SELECTION_IDS
from qorqut.bootstrap import extension_retire
from qorqut_operations.contracts import DomainError

MANIFEST = {"contract": 1, "id": "content", "name": "Content", "summary": "A synthetic content extension.",
            "version": "0.1.0", "delivery": "downloadable", "platforms": ["linux"],
            "requires": {"qorqbot": ">=1.8.0"}, "setup": {"kind": "none"},
            "agents": {"allowed": ["ordubashy"]}}
FACTORY = '''from qorqut.extensions import Extension


class Fake(Extension):
    id = "content"


def create(config=None):
    return Fake()
'''


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


class Instance(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.root, ignore_errors=True))
        self.paths = types.SimpleNamespace(
            instance_root=self.root, installed_extensions=self.root / "extensions",
            database=self.root / "operations" / ".runtime" / "operations.sqlite3",
            agentic_root=self.root / "operations" / "agentic")
        write(self.paths.instance_root / "config" / "extensions.json", '{"extensions": []}\n')

    def module(self, name=FACTORY):
        directory = self.root / "modules"
        write(directory / "fake_extension.py", name)
        sys.path.insert(0, str(directory))
        self.addCleanup(sys.path.remove, str(directory))

    def database(self, profiles=(), extensions=()):
        self.paths.database.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.paths.database)
        connection.execute("CREATE TABLE agent_profiles (agent_id TEXT, name TEXT, profile_json TEXT)")
        connection.execute("CREATE TABLE extensions (id TEXT, status TEXT, in_effect_json TEXT)")
        connection.executemany("INSERT INTO agent_profiles VALUES (?, ?, ?)",
                               [(agent, name, json.dumps(profile)) for agent, name, profile in profiles])
        connection.executemany("INSERT INTO extensions VALUES (?, ?, ?)",
                               [(ext, status, json.dumps(agents)) for ext, status, agents in extensions])
        connection.commit()
        connection.close()


class Preconditions(Instance):
    def test_an_absent_or_empty_folder_is_allowed(self):
        self.assertEqual(extension_retire.preconditions(self.paths, self.root / "export", "content"), [])
        (self.paths.installed_extensions / "content").mkdir(parents=True)
        self.assertEqual(extension_retire.preconditions(self.paths, self.root / "export", "content"), [])

    def test_a_folder_with_any_other_file_is_refused_and_names_it(self):
        folder = self.paths.installed_extensions / "content"
        write(folder / "README.md", "left over\n")
        refusals = extension_retire.preconditions(self.paths, self.root / "export", "content")
        self.assertEqual(len(refusals), 1)
        self.assertIn("README.md", refusals[0])
        self.assertIn(str(folder), refusals[0])

    def test_a_valid_contract_manifest_folder_is_allowed(self):
        folder = self.paths.installed_extensions / "content"
        write(folder / "extension.yaml", json.dumps(MANIFEST) + "\n")
        write(folder / "README.md", "the content extension\n")
        write(folder / "plugin" / "skills" / "content" / "SKILL.md",
              "---\nname: qorqut-plugin-content\ndescription: Synthetic content skill.\n---\n\n# Content\n")
        self.assertEqual(extension_retire.preconditions(self.paths, self.root / "export", "content"), [])
        self.assertEqual(extension_contract.load_manifest(folder).id, "content")

    def test_an_old_add_on_entry_that_still_selects_the_id_is_refused(self):
        self.module()
        write(self.paths.instance_root / "config" / "extensions.json",
              json.dumps({"extensions": [{"factory": "fake_extension:create", "config": {}}]}) + "\n")
        refusals = extension_retire.preconditions(self.paths, self.root / "export", "content")
        self.assertTrue(any("still selects 'content'" in text for text in refusals), refusals)

    def test_an_agent_profile_that_still_pins_the_plugin_is_refused(self):
        self.database(profiles=[("agent-1", "worker", {"role": {"id": "ordubashy"}, "plugins": [
            {"id": "content-creation", "version": "0.8.0", "digest": "sha256:" + "a" * 64, "config": {}}]})])
        refusals = extension_retire.preconditions(self.paths, self.root / "export", "content")
        self.assertTrue(any("worker" in text and "content-creation" in text for text in refusals), refusals)

    def test_only_the_active_package_sources_file_is_checked(self):
        folder = self.root / "release-src"
        write(folder / "extensions" / "content-library" / "plugin.yaml", "id: content-creation\n")
        write(self.paths.instance_root / "config" / "installation.json", json.dumps(
            {"package_sources": str(self.root / "package-sources.json")}) + "\n")
        write(self.root / "package-sources.json", json.dumps({
            "content-creation": {"kind": "plugin", "manifest": "plugin.yaml",
                                 "path": str(folder / "extensions" / "content-library")}}))
        # An entry of a file the installation does not name is never read.
        write(self.paths.instance_root / "config" / "package-sources-old.json", json.dumps({
            "content-creation": {"kind": "plugin", "manifest": "plugin.yaml", "path": str(folder)}}))
        refusals = extension_retire.preconditions(self.paths, self.root / "export", "content")
        self.assertTrue(any("content-creation" in text for text in refusals), refusals)
        self.assertTrue(any("content-library" in text for text in refusals), refusals)

    def test_inspect_reports_a_precondition_refusal_without_a_plan(self):
        self.module()
        write(self.paths.instance_root / "config" / "extensions.json",
              json.dumps({"extensions": [{"factory": "fake_extension:create", "config": {}}]}) + "\n")
        report = extension_retire.inspect(self.paths, self.root / "export", ["content"])
        self.assertIsNone(report["plan"])
        self.assertEqual(report["agents"], [])
        self.assertTrue(any("still selects 'content'" in text for text in report["refusals"]), report["refusals"])

    def test_apply_refuses_the_same_precondition_without_touching_the_instance(self):
        self.module()
        write(self.paths.instance_root / "config" / "extensions.json",
              json.dumps({"extensions": [{"factory": "fake_extension:create", "config": {}}]}) + "\n")
        with self.assertRaises(DomainError) as caught:
            extension_retire.apply(self.paths, self.root / "export", ["content"])
        self.assertEqual(caught.exception.code, "operation_conflict")
        self.assertIn("Retirement refused", caught.exception.message)

    def test_a_plan_that_names_the_package_sources_is_information_only(self):
        write(self.paths.instance_root / "config" / "installation.json", json.dumps(
            {"extensions": [{"factory": "fake_extension:create", "config": {}}]}) + "\n")
        self.module()
        information = extension_retire._installation_information(self.paths)
        self.assertEqual([item["id"] for item in information], ["content"])


class RecordTables(unittest.TestCase):
    """The retired-only tables stay, so a binding that records the id still re-verifies."""

    def test_every_retired_id_stays_in_the_record_tables(self):
        self.assertTrue(installation.RETIRED)
        for ext_id in installation.RETIRED:
            self.assertIn(ext_id, OPTIONAL)
            self.assertIn(ext_id, SELECTION_IDS)
            self.assertTrue(OPTIONAL[ext_id]["sources"] <= SOURCE_IDS)
            self.assertTrue(OPTIONAL[ext_id]["sources"] <= set(SOURCES))
            self.assertTrue({SOURCES[source] for source in OPTIONAL[ext_id]["sources"]})
        # The metadata source that carries the content owner's skills stays named for retained witnesses.
        self.assertIn("content-library", OPTIONAL["content"]["sources"])


class SkillLists(Instance):
    """The listing `inspect` prints: a pinned package's skills from the plan, plus the contract extension's, identically."""

    @staticmethod
    def inventory(with_content):
        packages = [{"id": "imported-roles", "native": {"enabled": True},
                     "entries": [{"id": "asset-role", "kind": "skill", "native": {"enabled": True}}]}]
        bindings = [{"kind": "role", "native_id": "ordubashy", "enabled": True, "template": False,
                     "entry_refs": ["imported-roles/asset-role"]}]
        if with_content:
            packages.append({"id": "imported-content", "native": {"enabled": True},
                             "entries": [{"id": "asset-content", "kind": "skill", "native": {"enabled": True}}]})
            bindings.append({"kind": "plugin", "native_id": "content-creation", "enabled": True, "template": False,
                             "entry_refs": ["imported-content/asset-content"]})
        return {"packages": packages, "bindings": bindings}

    def test_the_contract_extension_skill_appears_identically_before_and_after(self):
        self.database(profiles=[("agent-1", "worker", {"role": {"id": "ordubashy"}, "plugins": []})],
                      extensions=[("content", "ready", ["agent-1"])])
        write(self.paths.agentic_root / "plugins" / "content" / "agentic.yaml",
              "entries:\n- id: content\n  kind: skill\n  path: skills/content/SKILL.md\n")
        lists = extension_retire.skill_lists(self.paths, self.inventory(True), self.inventory(False))
        self.assertEqual([item["agent"] for item in lists], ["worker"])
        item = lists[0]
        self.assertTrue(item["identical"])
        self.assertEqual(item["before"], item["after"])
        self.assertIn("imported-roles/asset-role", item["before"])
        self.assertIn("extension/content/content", item["before"])
        self.assertNotIn("imported-content/asset-content", item["after"])

    def test_a_pinned_content_plugin_skill_is_listed_before_and_refused_by_the_precondition(self):
        self.database(profiles=[("agent-1", "worker", {"role": {"id": "ordubashy"}, "plugins": [
            {"id": "content-creation", "version": "0.8.0", "digest": "sha256:" + "a" * 64, "config": {}}]})])
        lists = extension_retire.skill_lists(self.paths, self.inventory(True), self.inventory(False))
        self.assertIn("imported-content/asset-content", lists[0]["before"])
        self.assertNotIn("imported-content/asset-content", lists[0]["after"])
        self.assertFalse(lists[0]["identical"])


if __name__ == "__main__":
    unittest.main()