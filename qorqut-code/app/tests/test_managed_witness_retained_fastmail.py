"""A retained managed update that witnessed a Fastmail selection still re-verifies, an upgrade plan for a binding that records
Fastmail is admitted by an export that has no component of its own for it, and both find Fastmail's guidance in the ``code/``
folder of its contract folder in the host component.

Every start re-derives each retained update from the sources it witnessed (``managed_witness.validate``), and the offline upgrade
keeps the selection its binding recorded. Fastmail's package used to be a component of its own in an export
(``extensions/qorqut-fastmail``, the package directly in it); it is in ``code/`` of ``qorqut-code/extensions/fastmail`` now. An
update retained from an export made before records the old component as the source's root and its files under that prefix; an
update made after records the ``code/`` folder. The check reads each from where its own record says, so neither stops passing.
The old layout is written here as that export carried it, into a copy of this checkout's own export.

Run from the repository root with the source directories on PYTHONPATH:
    python -m unittest discover -s qorqut-code/app/tests -p test_managed_witness_retained_fastmail.py
"""
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

from qorqut import source_snapshot as snapshot
from qorqut.agentic import managed_witness
from qorqut.agentic.installation import _active_inventory, connector_root, initialize_installation, prepare_installation
from qorqut.agentic.support import ImportFailure
from qorqut.agentic.upgrade import prepare_upgrade, public_plan
from qorqut.bootstrap.initialize import COMPONENT_SOURCES
from qorqut.instance_paths import InstancePaths
from qorqut_operations.contracts import DomainError

REPOSITORY = Path(__file__).resolve().parents[3]
EXPORTER = REPOSITORY / "qorqut-code" / "tools" / "export-unified.py"
FOLDER = Path("qorqut-code") / "extensions" / "fastmail"
OLD = Path("extensions") / "qorqut-fastmail"
INDEX = "qorqut_fastmail/resources/index.json"
GUIDE = "qorqut_fastmail/resources/email-management/providers/fastmail.md"
# What the old package held that the layer reads: the index of its guidance, and the two modules it embeds as metadata.
OLD_EXTENSION = '''"""The old Fastmail extension, as far as the instruction layer reads it."""
from qorqut.agentic.text import render


def guidance(agentic_view):
    return render(agentic_view, "fastmail", "qorqut_fastmail/resources/email-management/providers/fastmail.md")
'''
OLD_OPERATIONS = '"""The old Fastmail operations, as far as the instruction layer reads them."""\n'


def sign(export):
    """Write the manifest again over the files as they are now."""
    path = export / "SOURCE-MANIFEST.json"
    manifest = json.loads(path.read_text())
    for component in manifest["components"]:
        component["snapshot_sha256"] = snapshot.component_digest(export, component, manifest["components"])
    path.write_text(json.dumps(manifest, indent=2) + "\n")
    snapshot.validate_export(export)


def make_old(export, index):
    """The export as one made before the move carried Fastmail: no folder in the host component, and a component of its own."""
    shutil.rmtree(export / FOLDER)
    package = export / OLD / "qorqut_fastmail"
    (package / "resources").mkdir(parents=True)
    (package / "resources" / "index.json").write_text(index)
    (package / "extension.py").write_text(OLD_EXTENSION)
    (package / "operations.py").write_text(OLD_OPERATIONS)
    (export / OLD / "docs").mkdir()
    (export / OLD / "docs" / "OPERATIONS.md").write_text("The old operations page.\n")
    (export / OLD / "LICENSE").write_text("Licence text.\n")
    manifest = json.loads((export / "SOURCE-MANIFEST.json").read_text())
    manifest["components"].append({"name": "qorqut-fastmail", "destination": OLD.as_posix(), "commit": "a" * 40, "tree": "b" * 40,
                                   "snapshot_sha256": "0" * 64})
    (export / "SOURCE-MANIFEST.json").write_text(json.dumps(manifest, indent=2) + "\n")


class Retained(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        # Resolved: a link in the path is refused by the export check.
        cls.root = Path(folder.name).resolve()
        spec = importlib.util.spec_from_file_location("retained_fastmail_exporter", EXPORTER)
        exporter = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(exporter)
        commit = subprocess.run(["git", "-C", str(REPOSITORY), "rev-parse", "HEAD"],
                                check=True, capture_output=True, text=True).stdout.strip()
        exporter.export(REPOSITORY, commit, cls.root / "export")
        cls.index = (cls.root / "export" / FOLDER / "code" / INDEX).read_text()

    def export(self, name, *, old=False):
        """A copy of the export; with ``old`` the export as one made before the move carried Fastmail."""
        export = self.root / name
        shutil.copytree(self.root / "export", export)
        if old:
            make_old(export, self.index)
        sign(export)
        return export

    def retain(self, export, selected):
        """What a managed update retains for this selection, then the check every start makes over it."""
        prepared = prepare_installation(str(export), selected)
        manifest_raw = (export / "SOURCE-MANIFEST.json").read_bytes()
        seeds = {"management_seed": prepared["seed"], "overseer_seed": prepared["overseer_seed"]}
        witnesses = managed_witness.capture(str(export), json.loads(manifest_raw), prepared["inventory"], seeds)
        managed_witness.validate(str(export), manifest_raw, prepared["inventory"], seeds, witnesses, selected)
        return prepared["inventory"]

    @staticmethod
    def source(inventory):
        return next(source for source in inventory["sources"] if source["id"] == "fastmail")

    @staticmethod
    def package(inventory):
        return next(package for package in inventory["packages"] if package["id"] == "imported-fastmail-metadata")

    def test_a_new_update_reads_the_guidance_from_the_code_folder_of_the_host_component(self):
        export = self.export("new")
        self.assertTrue((export / FOLDER / "code" / INDEX).is_file())
        self.assertFalse((export / OLD).exists())
        inventory = self.retain(export, ["fastmail"])
        source = self.source(inventory)
        self.assertEqual(source["provenance_kind"], "committed_export")
        self.assertEqual(Path(source["root"]), export / FOLDER / "code")
        self.assertIn(INDEX, source["files"])
        self.assertIn("qorqut_fastmail/extension.py", source["files"])
        self.assertIn("fastmail-email-guidance", json.dumps(self.package(inventory)))
        self.assertTrue(any(entry["id"] == "fastmail-email-guidance" or str(entry.get("id", "")).endswith("fastmail-email-guidance")
                            for entry in self.package(inventory)["entries"]))
        self.assertEqual(managed_witness._location(source), ("qorqut-code", "extensions/fastmail/code/"))

    def test_an_update_retained_from_an_export_made_before_the_move_still_re_derives(self):
        export = self.export("old", old=True)
        self.assertFalse((export / FOLDER).exists())
        inventory = self.retain(export, ["fastmail"])
        source = self.source(inventory)
        self.assertEqual(Path(source["root"]), export / OLD)
        self.assertEqual(managed_witness._location(source), ("qorqut-fastmail", ""))
        self.assertIn(INDEX, source["files"])

    def test_both_layouts_give_the_same_guidance_package(self):
        new = self.retain(self.export("new-again"), ["fastmail"])
        old = self.retain(self.export("old-again", old=True), ["fastmail"])
        self.assertEqual(self.package(new)["entries"], self.package(old)["entries"])

    def test_opening_with_fastmail_no_longer_selected_switches_its_recorded_guidance_off(self):
        inventory = self.retain(self.export("off"), ["fastmail"])
        self.assertTrue(self.package(inventory)["native"]["enabled"])
        active = _active_inventory(None, inventory, set())
        self.assertFalse(next(p for p in active["packages"] if p["id"] == "imported-fastmail-metadata")["native"]["enabled"])
        self.assertFalse(next(s for s in active["sources"] if s["id"] == "fastmail")["enabled"])

    def test_an_update_with_no_fastmail_selected_has_none_of_it(self):
        inventory = self.retain(self.export("none"), [])
        self.assertNotIn("fastmail", {source["id"] for source in inventory["sources"]})

    def test_the_root_is_where_the_package_is(self):
        with tempfile.TemporaryDirectory() as temporary:
            component = Path(temporary)
            (component / "extensions" / "fastmail" / "code").mkdir(parents=True)
            self.assertEqual(connector_root(component, "fastmail"), component / "extensions" / "fastmail" / "code")
            self.assertEqual(connector_root(component, "telegram"), component / "extensions" / "telegram")
        with tempfile.TemporaryDirectory() as temporary:
            component = Path(temporary)
            (component / "extensions" / "fastmail").mkdir(parents=True)
            self.assertEqual(connector_root(component, "fastmail"), component / "extensions" / "fastmail")


class UpgradePlan(unittest.TestCase):
    """An instance whose instruction layer was made from an export that carried Fastmail as a component of its own, and the
    offline upgrade plan an export without that component makes for it."""

    @classmethod
    def setUpClass(cls):
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        cls.root = Path(folder.name).resolve()
        spec = importlib.util.spec_from_file_location("retained_fastmail_exporter", EXPORTER)
        exporter = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(exporter)
        commit = subprocess.run(["git", "-C", str(REPOSITORY), "rev-parse", "HEAD"],
                                check=True, capture_output=True, text=True).stdout.strip()
        cls.new = cls.root / "export"
        exporter.export(REPOSITORY, commit, cls.new)
        cls.old = cls.root / "old"
        shutil.copytree(cls.new, cls.old)
        make_old(cls.old, (cls.new / FOLDER / "code" / INDEX).read_text())
        sign(cls.old)
        manifest, _ = snapshot.validate_export(cls.old)
        sources = {item["name"]: item["destination"] for item in manifest["components"]}
        components = {name: (cls.old / sources[source] / sub).resolve() for name, (source, sub) in COMPONENT_SOURCES.items()}
        instance = cls.root / "instance"
        instance.mkdir(mode=0o700)
        cls.paths = InstancePaths(instance, components)
        initialize_installation(cls.paths, prepare_installation(str(cls.old), ["fastmail"]))
        cls.record = json.loads((instance / "config" / "agentic-layer.json").read_text())

    def test_the_binding_records_fastmail_and_the_old_export_had_a_component_for_it(self):
        self.assertEqual(self.record["selected_extensions"], ["fastmail"])
        names = {item["name"] for item in json.loads((self.old / "SOURCE-MANIFEST.json").read_text())["components"]}
        self.assertIn("qorqut-fastmail", names)
        self.assertNotIn("qorqut-fastmail", {item["name"] for item in json.loads((self.new / "SOURCE-MANIFEST.json").read_text())["components"]})

    def test_an_export_without_the_separate_component_is_admitted_and_keeps_the_recorded_selection(self):
        plan = public_plan(prepare_upgrade(self.paths, self.new))
        self.assertEqual((plan["selected_extensions"], plan["complete"], plan["conflicts"]), (["fastmail"], True, []))
        source = next(item for item in plan["target_inventory"]["sources"] if item["id"] == "fastmail")
        self.assertEqual(Path(source["root"]), self.new / FOLDER / "code")
        self.assertEqual(source["provenance_kind"], "committed_export")

    def test_the_plan_finds_the_guidance_and_the_call_that_names_its_source(self):
        plan = public_plan(prepare_upgrade(self.paths, self.new))
        inventory = plan["target_inventory"]
        package = next(item for item in inventory["packages"] if item["id"] == "imported-fastmail-metadata")
        self.assertIn("fastmail-email-guidance", json.dumps(package))
        self.assertTrue(package["native"]["enabled"])
        assets = {(item["path"], item["status"]) for item in inventory["assets"] if item.get("source_id") == "fastmail"}
        self.assertIn(("qorqut_fastmail/extension.py", "declared_composition"), assets)
        self.assertIn((INDEX, "preserved"), assets)
        self.assertIn(GUIDE, json.dumps(inventory))

    def test_only_the_packages_own_metadata_changes_and_the_old_docs_page_leaves_the_layers_copy(self):
        plan = public_plan(prepare_upgrade(self.paths, self.new))
        mine = sorted((change["op"], change["path"]) for change in plan["changes"] if "fastmail" in change["path"])
        self.assertIn(("delete", "plugins/imported-fastmail-metadata/native/docs/OPERATIONS.md"), mine)
        self.assertFalse([item for item in mine if item[0] == "delete" and "docs/" not in item[1]])
        self.assertTrue(all(item[1].startswith("plugins/imported-fastmail-metadata/") for item in mine))

    def test_an_export_that_has_neither_the_component_nor_the_folder_is_still_refused_by_name(self):
        without = self.root / "neither"
        shutil.copytree(self.new, without)
        shutil.rmtree(without / FOLDER)
        sign(without)
        # No installed distribution of the package is looked at: the refusal must not depend on what this interpreter has.
        with mock.patch("qorqut.agentic.installed_sources.installed_source", side_effect=ImportFailure("invalid_source", "Cannot use installed qorqut-fastmail: it is not installed")):
            with self.assertRaises(DomainError) as caught:
                prepare_upgrade(self.paths, without)
        self.assertEqual(caught.exception.code, "agentic_installation_invalid")
        self.assertEqual(list(caught.exception.details["missing_components"]), ["qorqut-fastmail"])


class Locations(unittest.TestCase):
    """Where the check looks for the Fastmail source a retained update names."""

    def test_fastmail_is_found_where_its_recorded_root_says(self):
        self.assertEqual(managed_witness._location({"id": "fastmail", "root": "/e/qorqut-code/extensions/fastmail/code"}),
                         ("qorqut-code", "extensions/fastmail/code/"))
        self.assertEqual(managed_witness._location({"id": "fastmail", "root": "/e/extensions/qorqut-fastmail"}), ("qorqut-fastmail", ""))
        self.assertEqual(managed_witness._location({"id": "fastmail"}), ("qorqut-fastmail", ""))
        self.assertEqual(managed_witness._location({"id": "fastmail", "provenance_kind": "installed_distribution"}), ("installed:fastmail", ""))
        # Another connector is never read from Fastmail's code folder, whatever its root says.
        self.assertEqual(managed_witness._location({"id": "whatsapp", "root": "/e/qorqut-code/extensions/fastmail/code"}),
                         ("qorqut-code", "extensions/whatsapp/"))


if __name__ == "__main__":
    unittest.main()
