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
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from qorqut import source_snapshot as snapshot
from qorqut.agentic import managed_witness, upgrade
from qorqut.agentic.installation import _active_inventory, connector_root, initialize_installation, prepare_installation
from qorqut.bootstrap.initialize import COMPONENT_SOURCES
from qorqut.instance_paths import InstancePaths
from qorqut_operations.contracts import DomainError

REPOSITORY = Path(__file__).resolve().parents[3]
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
        commit = subprocess.run(["git", "-C", str(REPOSITORY), "rev-parse", "HEAD"],
                                check=True, capture_output=True, text=True).stdout.strip()
        from instance_template import export_copy
        export_copy(REPOSITORY, commit, cls.root / "export")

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
        """What a managed update retains for this selection, then the check every start makes over it.

        The selection is the one a recorded binding holds, including an id the code table retires now: that is what a
        retained witness may name, so this fixture composes it through the historical path.
        """
        prepared = prepare_installation(str(export), selected, _historical=True)
        manifest_raw = (export / "SOURCE-MANIFEST.json").read_bytes()
        seeds = {"management_seed": prepared["seed"], "overseer_seed": prepared["overseer_seed"]}
        witnesses = managed_witness.capture(str(export), json.loads(manifest_raw), prepared["inventory"], seeds)
        managed_witness.validate(str(export), manifest_raw, prepared["inventory"], seeds, witnesses, selected)
        return prepared["inventory"]

    def test_the_three_connector_selection_preserves_a_role_error_and_prepares_when_fixed(self):
        selected = ["fastmail", "telegram", "whatsapp"]
        good = self.export("all-connectors", telegram="code")
        prepared = prepare_installation(good, selected)
        manifest, _ = snapshot.validate_export(good)
        names = {item["name"]: item["destination"] for item in manifest["components"]}
        components = {name: (good / names[component] / subdir).resolve()
                      for name, (component, subdir) in COMPONENT_SOURCES.items()}
        instance = self.root / "all-connectors-instance"
        instance.mkdir(mode=0o700)
        paths = InstancePaths(instance, components)
        initialize_installation(paths, prepared)

        broken = self.export("all-connectors-bad-role", telegram="code")
        catalog = broken / names["qorqut-agentic"] / ("src/qorqut_agentic/resources/defaults/"
                                                      "operations/imported-role-skills/agentic.yaml")
        text = catalog.read_text(encoding="utf-8")
        bad_text = text.replace("- id: asset-e7fd82311103ade31a44", "- id: owner-input")
        self.assertNotEqual(bad_text, text)
        catalog.write_text(bad_text, encoding="utf-8")
        sign(broken)
        with self.assertRaisesRegex(DomainError, "Bundle entries disagree with native bindings"):
            upgrade.prepare_upgrade(paths, broken)

        plan = upgrade.public_plan(upgrade.prepare_upgrade(paths, good))
        self.assertTrue(plan["complete"], plan["conflicts"])
        self.assertEqual(plan["selected_extensions"], selected)
        self.assertFalse(plan["conflicts"])

    def test_retained_owner_brief_replays_and_changed_witness_is_rejected(self):
        # An export from before the brief skill was removed: the former skill, its manifest entry and its role binding are
        # written back into this checkout's own export.
        export = self.export("owner-brief-historical", telegram="code")
        defaults = export / "qorqut-agentic/src/qorqut_agentic/resources/defaults"
        library = defaults / "operations/imported-role-skills"
        write(library / "native/skills/owner-brief/SKILL.md", skill("qorqut-role-owner-brief"))
        for catalog, before, entry in (
                (library / "agentic.yaml", "- id: asset-e7fd82311103ade31a44\n",
                 "- id: asset-9bd7eb5e776294ec8873\n  kind: skill\n  description: Prepare a brief for the owner.\n"
                 "  when_to_use: The owner asks for a brief.\n  path: native/skills/owner-brief/SKILL.md\n"),
                (defaults / "roles/imported-roles/native/roles/ordubashy/role.yaml", "- id: owner-input\n",
                 "- id: owner-brief\n  path: operations/imported-role-skills/native/skills/owner-brief/SKILL.md\n")):
            text = catalog.read_text(encoding="utf-8")
            self.assertEqual(text.count(before), 1)
            catalog.write_text(text.replace(before, entry + before), encoding="utf-8")
        sign(export)
        # Seal the export in a process of its own, then re-derive it here. Both run this checkout's code.
        script = '''
import base64, json, sys
from pathlib import Path
from qorqut.agentic import installation, managed_witness
root = Path(sys.argv[1])
assert Path(installation.__file__).resolve().is_relative_to(root.resolve())
prepared = installation.prepare_installation(str(root), [], _historical=True)
seeds = {"management_seed": prepared["seed"], "overseer_seed": prepared["overseer_seed"]}
manifest = json.loads((root / "SOURCE-MANIFEST.json").read_bytes())
witnesses = managed_witness.capture(str(root), manifest, prepared["inventory"], seeds)
encoded = {name: {path: base64.b64encode(body).decode("ascii") for path, body in files.items()}
           for name, files in seeds.items()}
print(json.dumps({"inventory": prepared["inventory"], "seeds": encoded, "witnesses": witnesses}))
'''
        env = dict(os.environ)
        env["PYTHONPATH"] = os.pathsep.join(str(export / path) for path in (
            "dependencies/document-history/src", "qorqut-agentic/src", "qorqut-code/app",
            "qorqut-code/qorqut-context", "qorqut-code/qorqut-operations", "services/email-engine",
            "qorqut-system/src"))
        sealed = json.loads(subprocess.run([sys.executable, "-B", "-c", script, str(export)], cwd=export, env=env,
                                           check=True, capture_output=True, text=True).stdout)
        standard, witnesses = sealed["inventory"], sealed["witnesses"]
        seeds = {name: {path: base64.b64decode(body) for path, body in files.items()}
                 for name, files in sealed["seeds"].items()}
        role = next(b for b in standard["bindings"] if b["kind"] == "role" and b["native_id"] == "ordubashy")
        self.assertIn({"native_skill_id": "owner-brief",
                       "canonical_entry": "imported-role-skills/asset-9bd7eb5e776294ec8873"}, role["skills"])
        manifest_raw = (export / "SOURCE-MANIFEST.json").read_bytes()
        managed_witness.validate(str(export), manifest_raw, standard, seeds, witnesses, [])

        files = witnesses["qorqut-agentic"]["used_files"]
        path = next(p for p in files if p.endswith("/owner-brief/SKILL.md"))
        original = files[path]["content_base64"]
        changed = base64.b64encode(base64.b64decode(original) + b"changed\n").decode("ascii")
        self.assertNotEqual(changed, original)
        files[path]["content_base64"] = changed
        with self.assertRaisesRegex(ValueError, "Source input does not match component witness"):
            managed_witness.validate(str(export), manifest_raw, standard, seeds, witnesses, [])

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
