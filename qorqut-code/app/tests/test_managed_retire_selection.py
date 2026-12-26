"""Retiring an instruction extension selection: the plan, its refusals and the retained record tables.

The instance is installed as one made before the retirement (its base binding records ``content``), from an export that
carries the synthetic content components. A retirement is then planned from a copy of this checkout's export that has no
content component at all, which is the case that used to be impossible.

Run from the repository root with the source directories on PYTHONPATH:
    python -m unittest discover -s qorqut-code/app/tests -p test_managed_retire_selection.py
"""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

from qorqut import source_snapshot as snapshot
from qorqut_agentic import AgenticLayer
from qorqut.agentic import installation, managed_plan
from qorqut.agentic.installation import REQUIRED_ROLES, initialize_installation, prepare_installation
from qorqut.agentic.upgrade import _requested_selection
from qorqut.bootstrap.initialize import COMPONENT_SOURCES
from qorqut.instance_paths import InstancePaths
from qorqut_operations.contracts import DomainError

REPOSITORY = Path(__file__).resolve().parents[3]
TEST_ROOT = "/dev/shm" if os.path.isdir("/dev/shm") and os.access("/dev/shm", os.W_OK) else None
SKILLS = ("content-creation", "content-foundations", "content-gallery", "content-demand-thinking", "pull-framework",
          "pull-framework-content")


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def skill(name):
    return f"---\nname: qorqut-plugin-{name}\ndescription: Synthetic {name} guidance.\n---\n\n# {name}\n"


def content_packages(export):
    """The two content components, as an export made while the old add-on still selected content carried them."""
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


def sign(export, extra=()):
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


class Selection(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = Path(tempfile.mkdtemp(dir=TEST_ROOT)).resolve()
        cls.addClassCleanup(shutil.rmtree, cls.root, True)
        # Resolved: a link in the path is refused by the export check.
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
        # The instance is one made before the retirement: its recorded selection names content.
        with mock.patch.object(installation, "RETIRED", frozenset()):
            initialize_installation(cls.paths, prepare_installation(str(cls.content), ["content"]))

    def prepared(self, export=None, **arguments):
        return managed_plan.prepare(self.paths, str(export if export is not None else self.base), **arguments)

    def test_a_retirement_plan_is_complete_and_drops_the_content_records(self):
        plan = self.prepared(retire_extensions=["content"])
        self.assertTrue(plan["complete"])
        self.assertEqual(plan["conflicts"], [])
        self.assertFalse(plan["no_change"])
        self.assertEqual(plan["extension_retire"], {"before": ["content"], "removed": ["content"]})
        self.assertNotIn("extension_install", plan)
        self.assertEqual(plan["selected_extensions"], [])
        self.assertNotIn("content", {source["id"] for source in plan["target_inventory"]["sources"]})
        self.assertNotIn("content-library", {source["id"] for source in plan["target_inventory"]["sources"]})
        self.assertFalse([package for package in plan["target_inventory"]["packages"]
                          if package["native"]["owner"] == "content"])
        self.assertEqual({binding["native_id"] for binding in plan["target_inventory"]["bindings"]
                          if binding["kind"] == "role" and binding["enabled"]}, set(REQUIRED_ROLES))
        retired = [change for change in plan["changes"]
                   if "imported-content" in change["path"] or "imported-content-templates" in change["path"]]
        self.assertTrue(retired)
        self.assertTrue(all(change["op"] == "delete" for change in retired))
        self.assertTrue(all(change["path"].startswith(("plugins/imported-content/", "plugins/imported-content-templates/"))
                            for change in retired), [change["path"] for change in retired])
        self.assertFalse([change for change in plan["changes"]
                          if change["op"] != "delete" and "imported-content" in change["path"]])
        self.assertEqual(plan["evidence"]["intent"], str(Path(plan["history"]["directory"])
                                                          / ("managed-intent-" + plan["plan_digest"] + ".json")))

    def test_a_retirement_needs_an_export_without_the_retired_sources(self):
        with self.assertRaises(DomainError) as caught:
            self.prepared(self.content, retire_extensions=["content"])
        self.assertEqual(caught.exception.code, "operation_conflict")
        self.assertIn("still supplies", caught.exception.message)
        self.assertEqual(list(caught.exception.details["sources"]), ["content", "content-library"])

    def test_a_smaller_selection_without_the_retirement_field_is_refused(self):
        with self.assertRaises(DomainError) as caught:
            self.prepared(selected_extensions=[])
        self.assertEqual(caught.exception.code, "operation_conflict")
        self.assertIn("separate operation", caught.exception.message)

    def test_an_install_and_a_retirement_cannot_be_one_operation(self):
        with self.assertRaises(DomainError) as caught:
            self.prepared(retire_extensions=["content"], install_extensions=True)
        self.assertEqual(caught.exception.code, "operation_conflict")
        self.assertIn("cannot be one operation", caught.exception.message)

    def test_only_an_id_the_code_table_retires_can_be_retired(self):
        for unknown in (["telegram"], ["content", "nonsense"]):
            with self.assertRaises(DomainError) as caught:
                self.prepared(retire_extensions=unknown)
            self.assertEqual(caught.exception.code, "invalid_plan")
            self.assertIn("retire", caught.exception.message.lower())
        with self.assertRaises(DomainError) as caught:
            self.prepared(retire_extensions=["telegram"])
        self.assertEqual(list(caught.exception.details["not_retired"]), ["telegram"])

    def test_an_id_the_selection_does_not_record_cannot_be_retired(self):
        with self.assertRaises(DomainError) as caught:
            self.prepared(retire_extensions=["paper"])
        self.assertEqual(caught.exception.code, "operation_conflict")
        self.assertEqual(list(caught.exception.details["not_installed"]), ["paper"])

    def test_a_retired_id_is_refused_by_a_fresh_installation(self):
        with self.assertRaises(DomainError) as caught:
            prepare_installation(str(self.content), ["content"])
        self.assertEqual(caught.exception.code, "agentic_installation_invalid")
        self.assertIn("content", caught.exception.message)

    def test_a_retired_id_is_refused_by_an_extension_install_and_an_explicit_request(self):
        with self.assertRaises(DomainError) as caught:
            self.prepared(selected_extensions=["content"], install_extensions=True)
        self.assertEqual(caught.exception.code, "invalid_plan")
        self.assertEqual(list(caught.exception.details["retired_extensions"]), ["content"])
        with self.assertRaises(DomainError) as caught:
            _requested_selection(["content"])
        self.assertEqual(caught.exception.code, "invalid_plan")

    def test_a_user_edited_file_of_the_retired_extension_is_refused_by_name(self):
        files = sorted((self.paths.agentic_root / "plugins" / "imported-content" / "native" / "skills").glob("*/SKILL.md"))
        self.assertTrue(files)
        target = files[0]
        relative = target.relative_to(self.paths.agentic_root).as_posix()
        body = target.read_bytes()
        layer = AgenticLayer.open(self.paths.agentic_root, self.paths.agentic_runtime, attribution_source="host_installer")

        def edit(content):
            current = target.read_bytes()
            layer.authoring.apply(
                {"actor_id": "owner", "actor_kind": "human", "reason": "An owner edit of a retired file"},
                [{"op": "edit", "path": relative, "expected_sha256": hashlib.sha256(current).hexdigest(),
                  "content": content}])
            layer.history.commit("An owner edit of a retired file", [relative])

        try:
            edit(body.decode() + "\nAn owner edit.\n")
            with self.assertRaises(DomainError) as caught:
                self.prepared(retire_extensions=["content"])
            self.assertEqual(caught.exception.code, "operation_conflict")
            self.assertIn(relative, caught.exception.message)
        finally:
            edit(body.decode())
        self.assertEqual(target.read_bytes(), body)

    def test_the_retired_tables_keep_the_ids(self):
        from qorqut.agentic.installation import OPTIONAL, RETIRED, SOURCES
        from qorqut.agentic.upgrade import SELECTION_IDS
        for ext_id in RETIRED:
            self.assertIn(ext_id, OPTIONAL)
            self.assertIn(ext_id, SELECTION_IDS)
            self.assertTrue({SOURCES[source] for source in OPTIONAL[ext_id]["sources"]})


if __name__ == "__main__":
    unittest.main()
