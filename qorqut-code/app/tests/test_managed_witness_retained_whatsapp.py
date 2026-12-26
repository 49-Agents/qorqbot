"""A retained managed update that witnessed a WhatsApp selection still re-verifies, and a new one finds WhatsApp's guidance in
the ``code/`` folder of its contract folder.

Every start re-derives each retained update from the sources it witnessed (``managed_witness.validate``). WhatsApp's package
used to sit directly in ``qorqut-code/extensions/whatsapp/``; it is in ``code/`` there now. An update retained from an export
made before the move recorded the folder itself as the source's root and its files under that prefix; an update made after
records the ``code/`` folder. The check reads each from where its own record says, so neither stops passing. The sources are
written here as each export carries them, into a copy of this checkout's own export.

Run from the repository root with the source directories on PYTHONPATH:
    python -m unittest discover -s qorqut-code/app/tests -p test_managed_witness_retained_whatsapp.py
"""
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from qorqut import source_snapshot as snapshot
from qorqut.agentic import managed_witness
from qorqut.agentic.installation import _active_inventory, connector_root, prepare_installation

REPOSITORY = Path(__file__).resolve().parents[3]
EXPORTER = REPOSITORY / "qorqut-code" / "tools" / "export-unified.py"
FOLDER = Path("qorqut-code") / "extensions" / "whatsapp"


def sign(export):
    """Write the manifest again over the files as they are now."""
    path = export / "SOURCE-MANIFEST.json"
    manifest = json.loads(path.read_text())
    for component in manifest["components"]:
        component["snapshot_sha256"] = snapshot.component_digest(export, component, manifest["components"])
    path.write_text(json.dumps(manifest, indent=2) + "\n")
    snapshot.validate_export(export)


class Retained(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        # Resolved: a link in the path is refused by the export check.
        cls.root = Path(folder.name).resolve()
        spec = importlib.util.spec_from_file_location("retained_whatsapp_exporter", EXPORTER)
        exporter = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(exporter)
        commit = subprocess.run(["git", "-C", str(REPOSITORY), "rev-parse", "HEAD"],
                                check=True, capture_output=True, text=True).stdout.strip()
        exporter.export(REPOSITORY, commit, cls.root / "export")

    def export(self, name, *, old=False):
        """A copy of the export; with ``old`` the folder as an export made before the move carried it: the package directly
        in the folder, no ``code/``."""
        export = self.root / name
        shutil.copytree(self.root / "export", export)
        folder = export / FOLDER
        if old:
            shutil.move(str(folder / "code" / "qorqut_whatsapp"), str(folder / "qorqut_whatsapp"))
            shutil.move(str(folder / "code" / "pyproject.toml"), str(folder / "pyproject.toml"))
            shutil.rmtree(folder / "code")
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
        return next(source for source in inventory["sources"] if source["id"] == "whatsapp")

    @staticmethod
    def package(inventory):
        return next(package for package in inventory["packages"] if package["id"] == "imported-whatsapp")

    def test_a_new_update_reads_the_guidance_from_the_code_folder(self):
        export = self.export("new")
        self.assertTrue((export / FOLDER / "code" / "qorqut_whatsapp" / "index.json").is_file())
        inventory = self.retain(export, ["whatsapp"])
        source = self.source(inventory)
        self.assertEqual(source["provenance_kind"], "committed_export")
        self.assertEqual(Path(source["root"]), export / FOLDER / "code")
        self.assertIn("qorqut_whatsapp/index.json", source["files"])
        self.assertIn("qorqut_whatsapp/extension.py", source["files"])
        entries = [entry["id"] for entry in self.package(inventory)["entries"]]
        self.assertEqual(len(entries), 1)
        self.assertIn("whatsapp-guidance", json.dumps(self.package(inventory)))
        self.assertEqual(managed_witness._location(source), ("qorqut-code", "extensions/whatsapp/code/"))

    def test_an_update_retained_from_an_export_made_before_the_move_still_re_derives(self):
        export = self.export("old", old=True)
        self.assertFalse((export / FOLDER / "code").exists())
        inventory = self.retain(export, ["whatsapp"])
        source = self.source(inventory)
        self.assertEqual(Path(source["root"]), export / FOLDER)
        self.assertEqual(managed_witness._location(source), ("qorqut-code", "extensions/whatsapp/"))
        self.assertIn("qorqut_whatsapp/index.json", source["files"])

    def test_both_layouts_give_the_same_guidance_package(self):
        new = self.retain(self.export("new-again"), ["whatsapp"])
        old = self.retain(self.export("old-again", old=True), ["whatsapp"])
        self.assertEqual(self.package(new)["entries"], self.package(old)["entries"])
        self.assertEqual(self.source(new)["files"], self.source(old)["files"])

    def test_opening_with_whatsapp_no_longer_selected_switches_its_recorded_guidance_off(self):
        inventory = self.retain(self.export("off"), ["whatsapp"])
        self.assertTrue(self.package(inventory)["native"]["enabled"])
        active = _active_inventory(None, inventory, set())
        self.assertFalse(next(p for p in active["packages"] if p["id"] == "imported-whatsapp")["native"]["enabled"])
        self.assertFalse(next(s for s in active["sources"] if s["id"] == "whatsapp")["enabled"])

    def test_an_update_with_no_whatsapp_selected_has_none_of_it(self):
        inventory = self.retain(self.export("none"), [])
        self.assertNotIn("whatsapp", {source["id"] for source in inventory["sources"]})

    def test_the_root_is_where_the_package_is(self):
        folder = Path("/export/qorqut-code")
        with tempfile.TemporaryDirectory() as temporary:
            component = Path(temporary)
            (component / "extensions" / "whatsapp" / "code").mkdir(parents=True)
            self.assertEqual(connector_root(component, "whatsapp"), component / "extensions" / "whatsapp" / "code")
            self.assertEqual(connector_root(component, "telegram"), component / "extensions" / "telegram")
        with tempfile.TemporaryDirectory() as temporary:
            component = Path(temporary)
            (component / "extensions" / "whatsapp").mkdir(parents=True)
            self.assertEqual(connector_root(component, "whatsapp"), component / "extensions" / "whatsapp")
        self.assertEqual(folder.name, "qorqut-code")


class Locations(unittest.TestCase):
    """Where the check looks for each source a retained update names."""

    def test_the_installed_connectors_the_check_accepts(self):
        for source in ("telegram", "whatsapp", "fastmail"):
            self.assertEqual(managed_witness._location({"id": source, "provenance_kind": "installed_distribution"}),
                             ("installed:" + source, ""))

    def test_whatsapp_is_found_where_its_recorded_root_says(self):
        self.assertEqual(managed_witness._location({"id": "whatsapp", "root": "/e/qorqut-code/extensions/whatsapp"}),
                         ("qorqut-code", "extensions/whatsapp/"))
        self.assertEqual(managed_witness._location({"id": "whatsapp", "root": "/e/qorqut-code/extensions/whatsapp/code"}),
                         ("qorqut-code", "extensions/whatsapp/code/"))
        self.assertEqual(managed_witness._location({"id": "whatsapp"}), ("qorqut-code", "extensions/whatsapp/"))
        # Another connector is never read from a code folder, whatever its root says.
        self.assertEqual(managed_witness._location({"id": "telegram", "root": "/e/qorqut-code/extensions/whatsapp/code"}),
                         ("qorqut-code", "extensions/telegram/"))


if __name__ == "__main__":
    unittest.main()
