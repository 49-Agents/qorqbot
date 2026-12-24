"""A retained managed update that witnessed a Telegram or Content selection still re-verifies.

Every start re-derives each retained update from the sources it witnessed (``managed_witness.validate``). An instance
whose history holds a Telegram or Content selection must keep passing that check, so the entries that read those
selections stay: where a source is looked up (``_location``), the selection names the update may carry, and the
inventory composition for each. The sources are written here, as an older export carried them, into a copy of this
checkout's own export: Telegram's package directly in its folder, with its guidance text at the path such an export
declares, while an export made now is read from the ``code/`` folder of its contract folder. Neither package folder has
to exist in the checkout for the old layout.

Run from the repository root with the source directories on PYTHONPATH:
    python -m unittest discover -s qorqut-code/app/tests -p test_managed_witness_retained_connectors.py
"""
import base64
import hashlib
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

from qorqut import source_snapshot as snapshot
from qorqut.agentic import managed_witness, upgrade
from qorqut.agentic.installation import _active_inventory, connector_root, prepare_installation

REPOSITORY = Path(__file__).resolve().parents[3]
EXPORTER = REPOSITORY / "qorqut-code" / "tools" / "export-unified.py"
SKILLS = ("content-creation", "content-foundations", "content-gallery", "content-demand-thinking", "pull-framework",
          "pull-framework-content")
TELEGRAM_EXTENSION = '''"""A connector whose guidance text is supplied by the instruction library."""
from qorqut.agentic.text import render


class Telegram:
    def operation_guidance(self):
        return {"telegram_send": lambda view: render(view, "telegram", "qorqut_telegram/resources/telegram-replies.md")}
'''
TELEGRAM_INDEX = {"schema_version": 2, "entries": [
    {"id": "telegram-guidance", "path": "qorqut_telegram/resources/telegram-replies.md", "parameters": [],
     "source_site": "qorqut_telegram/extension.py:Telegram.operation_guidance"}]}
# The source library keeps Telegram's guidance at ``qorqut_telegram/guidance.md`` now. An export made before its contract
# folder carried the same text at ``qorqut_telegram/resources/telegram-replies.md``, which the alias index still names for
# the updates retained from one, so an export below carries the text at both places as its own layout needs.
TELEGRAM_GUIDANCE = Path("qorqut-agentic/src/qorqut_agentic/resources/defaults/operations/source-instructions"
                         "/telegram/qorqut_telegram/guidance.md")
TELEGRAM_OLD_GUIDANCE = Path("qorqut-agentic/src/qorqut_agentic/resources/defaults/operations/source-instructions"
                             "/telegram/qorqut_telegram/resources/telegram-replies.md")


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def skill(name):
    return f"---\nname: {name}\ndescription: Synthetic {name} guidance.\n---\n\n# {name}\n"


def telegram_package(folder):
    write(folder / "__init__.py", "")
    write(folder / "extension.py", TELEGRAM_EXTENSION)
    write(folder / "resources" / "index.json", json.dumps(TELEGRAM_INDEX, indent=2) + "\n")


def write_old_guidance(export):
    """The reply text at the path a package read from the folder declares, as such an export carried it."""
    write(export / TELEGRAM_OLD_GUIDANCE, (REPOSITORY / TELEGRAM_GUIDANCE).read_text())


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


def sign(export, extra=()):
    """Add components, and write the manifest again over the files as they are now."""
    path = export / "SOURCE-MANIFEST.json"
    manifest = json.loads(path.read_text())
    manifest["components"].extend({"name": name, "destination": destination, "commit": "a" * 40, "tree": "b" * 40}
                                  for name, destination in extra)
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
        spec = importlib.util.spec_from_file_location("retained_connectors_exporter", EXPORTER)
        exporter = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(exporter)
        commit = subprocess.run(["git", "-C", str(REPOSITORY), "rev-parse", "HEAD"],
                                check=True, capture_output=True, text=True).stdout.strip()
        exporter.export(REPOSITORY, commit, cls.root / "export")

    def export(self, name, *, telegram=None, content=False):
        """A copy of the export with the sources an older build carried: a Telegram folder in the host component, and
        the two Content components. ``telegram`` says which Telegram that export carried: ``"folder"`` its package
        directly in the folder, as an export made before the contract folder did, ``"installed"`` nothing in the folder
        because the package came from an installed wheel, and ``"code"`` this checkout's own contract folder."""
        export = self.root / name
        shutil.copytree(self.root / "export", export)
        package = export / "qorqut-code" / "extensions" / "telegram"
        if telegram != "code":
            shutil.rmtree(package, ignore_errors=True)
        if telegram == "folder":
            telegram_package(package / "qorqut_telegram")
            write_old_guidance(export)
        elif telegram == "installed":
            write_old_guidance(export)
        extra = ()
        if content:
            content_packages(export)
            extra = (("qorqut-content", "extensions/qorqut-content"), ("content-library", "extensions/content-library"))
        sign(export, extra)
        return export

    def retain(self, export, selected):
        """What a managed update retains for this selection, then the check every start makes over it."""
        prepared = prepare_installation(str(export), selected)
        manifest_raw = (export / "SOURCE-MANIFEST.json").read_bytes()
        seeds = {"management_seed": prepared["seed"], "overseer_seed": prepared["overseer_seed"]}
        witnesses = managed_witness.capture(str(export), json.loads(manifest_raw), prepared["inventory"], seeds)
        managed_witness.validate(str(export), manifest_raw, prepared["inventory"], seeds, witnesses, selected)
        return prepared["inventory"]

    def test_a_telegram_selection_read_from_its_source_folder(self):
        inventory = self.retain(self.export("telegram", telegram="folder"), ["telegram"])
        self.assertEqual({s["id"]: s["provenance_kind"] for s in inventory["sources"]}["telegram"], "committed_export")
        # Opening that installation with the connector no longer selected still switches its recorded guidance off.
        package = next(p for p in inventory["packages"] if p["id"] == "imported-telegram")
        self.assertTrue(package["native"]["enabled"])
        active = _active_inventory(None, inventory, set())
        self.assertFalse(next(p for p in active["packages"] if p["id"] == "imported-telegram")["native"]["enabled"])
        self.assertFalse(next(s for s in active["sources"] if s["id"] == "telegram")["enabled"])

    def test_a_telegram_selection_read_from_the_code_folder_of_its_contract_folder(self):
        export = self.export("telegram-code", telegram="code")
        folder = export / "qorqut-code" / "extensions" / "telegram"
        self.assertTrue((folder / "code" / "qorqut_telegram" / "index.json").is_file())
        inventory = self.retain(export, ["telegram"])
        source = next(source for source in inventory["sources"] if source["id"] == "telegram")
        self.assertEqual(Path(source["root"]), folder / "code")
        self.assertIn("qorqut_telegram/index.json", source["files"])
        self.assertIn("qorqut_telegram/extension.py", source["files"])
        self.assertEqual(managed_witness._location(source), ("qorqut-code", "extensions/telegram/code/"))
        package = next(p for p in inventory["packages"] if p["id"] == "imported-telegram")
        self.assertEqual([entry["id"] for entry in package["entries"]], ["telegram-guidance"])

    def test_both_telegram_layouts_carry_the_same_reply_text(self):
        def guidance(inventory):
            package = next(p for p in inventory["packages"] if p["id"] == "imported-telegram")
            (path, item), = [(path, item) for path, item in package["files"].items() if path.endswith(".md")]
            return path.rsplit("/", 1)[-1], item["sha256"]

        new = guidance(self.retain(self.export("text-new", telegram="code"), ["telegram"]))
        old = guidance(self.retain(self.export("text-old", telegram="folder"), ["telegram"]))
        self.assertEqual(old[0], "telegram-replies.md")
        self.assertEqual(new[0], "guidance.md")
        self.assertEqual(new[1], old[1])

    def test_a_content_selection(self):
        inventory = self.retain(self.export("content", content=True), ["content"])
        self.assertTrue({"content", "content-library"} <= {s["id"] for s in inventory["sources"]})

    def test_both_selected_together(self):
        inventory = self.retain(self.export("both", telegram="folder", content=True), ["content", "telegram"])
        self.assertTrue({"content", "content-library", "telegram"} <= {s["id"] for s in inventory["sources"]})

    def test_a_telegram_selection_read_from_an_installed_distribution(self):
        export = self.export("installed", telegram="installed")
        site = self.root / "site"
        telegram_package(site / "qorqut_telegram")
        files = {path.relative_to(site).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
                 for path in sorted(site.rglob("*")) if path.is_file()}
        distribution = {"root": str(site), "distribution": "qorqut-telegram", "version": "1.0",
                        "distribution_record_sha256": "c" * 64, "distribution_files": files}
        with mock.patch("qorqut.agentic.installed_sources.installed_source", return_value=distribution):
            inventory = self.retain(export, ["telegram"])
        self.assertEqual({s["id"]: s["provenance_kind"] for s in inventory["sources"]}["telegram"], "installed_distribution")


class Selections(unittest.TestCase):
    def test_a_binding_that_recorded_either_selection_is_still_read_by_the_offline_upgrade(self):
        self.assertEqual(upgrade._installed_selection({"selected_extensions": ["content", "telegram"]}), ["content", "telegram"])


class Locations(unittest.TestCase):
    """Where the check looks for each source a retained update names."""

    def test_the_installed_connectors_the_check_accepts(self):
        for source in ("telegram", "whatsapp", "fastmail"):
            self.assertEqual(managed_witness._location({"id": source, "provenance_kind": "installed_distribution"}),
                             ("installed:" + source, ""))
        with self.assertRaises(ValueError):
            managed_witness._location({"id": "content", "provenance_kind": "installed_distribution"})

    def test_the_standard_sources_the_check_accepts(self):
        self.assertEqual(managed_witness._location({"id": "telegram"}), ("qorqut-code", "extensions/telegram/"))
        self.assertEqual(managed_witness._location({"id": "content"}), ("qorqut-content", ""))
        self.assertEqual(managed_witness._location({"id": "content-library"}), ("content-library", ""))

    def test_telegram_is_found_where_its_recorded_root_says(self):
        self.assertEqual(managed_witness._location({"id": "telegram", "root": "/e/qorqut-code/extensions/telegram"}),
                         ("qorqut-code", "extensions/telegram/"))
        self.assertEqual(managed_witness._location({"id": "telegram", "root": "/e/qorqut-code/extensions/telegram/code"}),
                         ("qorqut-code", "extensions/telegram/code/"))

    def test_the_root_is_where_the_package_is(self):
        with tempfile.TemporaryDirectory() as temporary:
            component = Path(temporary)
            (component / "extensions" / "telegram" / "code").mkdir(parents=True)
            self.assertEqual(connector_root(component, "telegram"), component / "extensions" / "telegram" / "code")
        with tempfile.TemporaryDirectory() as temporary:
            component = Path(temporary)
            (component / "extensions" / "telegram").mkdir(parents=True)
            self.assertEqual(connector_root(component, "telegram"), component / "extensions" / "telegram")


if __name__ == "__main__":
    unittest.main()
