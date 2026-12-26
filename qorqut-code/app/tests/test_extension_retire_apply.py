"""The offline host retirement command: inspect the plan and each agent's skills, then apply it.

The instance is installed as one made before the retirement (its base binding records content) from an export that carries
the synthetic content components. The host command then inspects and retires content against this checkout's export,
which no longer carries them, under instance ownership. The installed contract extension and an unrelated old-layout
workspace folder must be left exactly as they were.

Run from the repository root with the source directories on PYTHONPATH:
    python -m unittest discover -s qorqut-code/app/tests -p test_extension_retire_apply.py
"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

from qorqut import extension_contract, source_snapshot as snapshot
from qorqut.agentic import installation, managed_ancestry, managed_journal
from qorqut.agentic.installation import initialize_installation, prepare_installation
from qorqut.agentic.upgrade import read_binding, read_binding_bytes
from qorqut.bootstrap import extension_retire
from qorqut.bootstrap.initialize import COMPONENT_SOURCES
from qorqut.instance_paths import InstancePaths
from qorqut.private_files import read_private_file

REPOSITORY = Path(__file__).resolve().parents[3]
TEST_ROOT = "/dev/shm" if os.path.isdir("/dev/shm") and os.access("/dev/shm", os.W_OK) else None
SKILLS = ("content-creation", "content-foundations", "content-gallery", "content-demand-thinking", "pull-framework",
          "pull-framework-content")
MANIFEST = {"contract": 1, "id": "content", "name": "Content", "summary": "A synthetic content extension.",
            "version": "0.1.0", "delivery": "downloadable", "platforms": ["linux"],
            "requires": {"qorqbot": ">=1.8.0"}, "setup": {"kind": "none"},
            "agents": {"allowed": ["ordubashy"]}}


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def skill(name):
    return (f"---\nname: qorqut-plugin-{name}\ndescription: Synthetic {name} guidance.\n"
            f"read_for: synthetic {name} tasks\n---\n\n# {name}\n")


def content_packages(export):
    content, library = export / "extensions" / "qorqut-content", export / "extensions" / "content-library"
    for name in SKILLS:
        write(content / "skills" / name / "SKILL.md", skill(name))
    write(content / "experiences" / "case-studies" / "one.md", "A synthetic case study.\n")
    write(content / "PROVENANCE.md", "Synthetic provenance.\n")
    manifest = "id: {}\ntools: tools.yaml\nrules: rules.yaml\nconfig_schema: config.schema.json\n"
    write(content / "templates" / "creative-channel" / "plugin.yaml", manifest.format("creative-channel") + "skills: []\n")
    write(library / "plugin.yaml", manifest.format("content-creation")
          + "skills:\n  - id: content-creation\n    path: skills/content-creation/SKILL.md\n")
    write(library / "skills" / "content-creation" / "SKILL.md", skill("content-creation"))
    for folder in (content / "templates" / "creative-channel", library):
        for name in ("tools.yaml", "rules.yaml", "config.schema.json"):
            write(folder / name, "{}\n")


def sign(export, extra):
    path = export / "SOURCE-MANIFEST.json"
    manifest = json.loads(path.read_text())
    manifest["components"].extend({"name": name, "destination": destination, "commit": "a" * 40, "tree": "b" * 40}
                                  for name, destination in extra)
    for component in manifest["components"]:
        component["snapshot_sha256"] = snapshot.component_digest(export, component, manifest["components"])
    path.write_text(json.dumps(manifest, indent=2) + "\n")
    snapshot.validate_export(export)


def exported(root):
    commit = subprocess.run(["git", "-C", str(REPOSITORY), "rev-parse", "HEAD"],
                            check=True, capture_output=True, text=True).stdout.strip()
    from instance_template import export_copy
    export_copy(REPOSITORY, commit, root)


def components(export):
    manifest, _ = snapshot.validate_export(export)
    sources = {item["name"]: item["destination"] for item in manifest["components"]}
    return {name: (export / sources[source] / sub).resolve() for name, (source, sub) in COMPONENT_SOURCES.items()}


def contract_extension(folder):
    write(folder / "extension.yaml", json.dumps(MANIFEST, indent=2) + "\n")
    write(folder / "README.md", "The installed content extension.\n")
    write(folder / "plugin" / "plugin.yaml",
          "id: content\ntools: tools.yaml\nrules: rules.yaml\nconfig_schema: config.schema.json\nskills: []\n")
    for name in ("tools.yaml", "rules.yaml", "config.schema.json"):
        write(folder / "plugin" / name, "{}\n")
    write(folder / "plugin" / "skills" / "content" / "SKILL.md", skill("content"))


class Retirement(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = Path(tempfile.mkdtemp(dir=TEST_ROOT)).resolve()
        cls.addClassCleanup(shutil.rmtree, cls.root, True)
        cls.base = cls.root / "export"
        exported(cls.base)
        cls.content = cls.root / "content"
        shutil.copytree(cls.base, cls.content)
        content_packages(cls.content)
        sign(cls.content, (("qorqut-content", "extensions/qorqut-content"),
                           ("content-library", "extensions/content-library")))
        instance = cls.root / "instance"
        instance.mkdir(mode=0o700)
        cls.paths = InstancePaths(instance, components(cls.content))
        with mock.patch.object(installation, "RETIRED", frozenset()):
            initialize_installation(cls.paths, prepare_installation(str(cls.content), ["content"]))
        write(cls.paths.instance_root / "config" / "extensions.json", '{"extensions": []}\n')
        cls.extension = cls.paths.installed_extensions / "content"
        contract_extension(cls.extension)
        cls.leftover = (cls.paths.instance_root / "operations" / "agents" / "worker" / ".claude" / "skills"
                        / "bazarlyk-plugin-content-foundations" / "SKILL.md")
        write(cls.leftover, "An old-layout skill folder, outside the instruction layer.\n")
        cls.report = extension_retire.inspect(cls.paths, cls.base, ["content"])
        cls.result = extension_retire.apply(cls.paths, cls.base, ["content"])
        cls.record, _ = read_binding(cls.paths)

    def test_inspect_shows_the_retirement_and_each_agent_s_identical_skills(self):
        self.assertEqual(self.report["refusals"], [])
        self.assertIsNotNone(self.report["plan"])
        self.assertEqual(self.report["plan"]["extension_retire"], {"before": ["content"], "removed": ["content"]})
        self.assertNotIn("content", self.report["plan"]["target_inventory"]["sources"])
        for agent in self.report["agents"]:
            self.assertTrue(agent["identical"], agent)

    def test_apply_retires_the_selection_and_walks_the_chain(self):
        self.assertEqual(self.result["state"], "retired")
        self.assertEqual(self.result["retired"], ["content"])
        self.assertGreater(self.result["changes"]["delete"], 0)
        self.assertEqual(self.record["selected_extensions"], [])
        self.assertNotIn("content", {source["id"] for source in self.record["inventory"]["sources"]})
        managed_ancestry.verify(self.paths, self.record, read_binding_bytes(self.paths), layout_intents=[])
        evidence = managed_journal.discover(self.paths)
        self.assertEqual(len(evidence), 1)
        self.assertEqual(json.loads(self._intent(evidence))["plan"]["extension_retire"],
                         {"before": ["content"], "removed": ["content"]})

    def test_the_contract_extension_and_the_workspace_leftover_are_untouched(self):
        self.assertEqual(extension_contract.load_manifest(self.extension).id, "content")
        self.assertEqual((self.extension / "README.md").read_text(), "The installed content extension.\n")
        self.assertIn("An old-layout skill folder", self.leftover.read_text())

    def _intent(self, evidence):
        return read_private_file(next(iter(evidence.values()))["intent"], max_bytes=64 * 1024 * 1024)


if __name__ == "__main__":
    unittest.main()
