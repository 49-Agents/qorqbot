"""Helpers shared by the retirement and Watcher-replay chain tests.

These build a verified export of this checkout, the synthetic content and paper components an export made while the old
add-ons still supplied them carried, and an older roles source that predates the Watcher role. They are not tests.
"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

import yaml

from qorqut import source_snapshot as snapshot
from qorqut.bootstrap.initialize import COMPONENT_SOURCES

REPOSITORY = Path(__file__).resolve().parents[3]
TEST_ROOT = "/dev/shm" if os.path.isdir("/dev/shm") and os.access("/dev/shm", os.W_OK) else None
SKILLS = ("content-creation", "content-foundations", "content-gallery", "content-demand-thinking", "pull-framework",
          "pull-framework-content")
CONTENT = (("qorqut-content", "extensions/qorqut-content"), ("content-library", "extensions/content-library"))
PAPER = (("qorqut-paper", "extensions/qorqut-paper"),)
ATTRIBUTION = {"actor_id": "synthetic-retirement", "actor_kind": "human", "reason": "A synthetic offline update"}
MANIFEST = {"contract": 1, "id": "content", "name": "Content", "summary": "A synthetic content extension.",
            "version": "0.1.0", "delivery": "downloadable", "platforms": ["linux"],
            "requires": {"qorqbot": ">=1.8.0"}, "setup": {"kind": "none"},
            "agents": {"allowed": ["ordubashy"]}}
INDEX = {"schema_version": 1, "entries": [
    {"id": "prepared", "path": "qorqut_paper/agentic-assets/prepared.md", "parameters": [],
     "source_site": "qorqut_paper/native.py:PaperNative.orientation"},
    {"id": "unprepared-owner", "path": "qorqut_paper/agentic-assets/unprepared-owner.md", "parameters": [],
     "source_site": "qorqut_paper/native.py:PaperNative.orientation"},
    {"id": "unprepared-worker", "path": "qorqut_paper/agentic-assets/unprepared-worker.md", "parameters": [],
     "source_site": "qorqut_paper/native.py:PaperNative.orientation"},
    {"id": "guidance", "path": "qorqut_paper/agentic-assets/guidance.md", "parameters": [],
     "source_site": "qorqut_paper/native.py:PaperNative.guidance"}]}
NATIVE = '''"""Synthetic paper native guidance."""
from qorqut.agentic.text import render


class PaperNative:
    def orientation(self, view):
        return (render(view, "paper", "qorqut_paper/agentic-assets/prepared.md"),
                render(view, "paper", "qorqut_paper/agentic-assets/unprepared-owner.md"),
                render(view, "paper", "qorqut_paper/agentic-assets/unprepared-worker.md"))

    def guidance(self, view):
        return render(view, "paper", "qorqut_paper/agentic-assets/guidance.md")
'''


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def skill(name):
    return (f"---\nname: qorqut-plugin-{name}\ndescription: Synthetic {name} guidance.\n"
            f"read_for: synthetic {name} tasks\n---\n\n# {name}\n")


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


def paper_packages(export):
    """The metadata-only paper component, as an export that still supplied it carried it."""
    paper = export / "extensions" / "qorqut-paper" / "qorqut_paper"
    write(paper / "native.py", NATIVE)
    write(paper / "extension.py", '"""Synthetic paper extension."""\n')
    write(paper / "outreach.py", '"""Synthetic paper outreach."""\n')
    write(paper / "agentic-assets" / "index.json", json.dumps(INDEX, indent=2) + "\n")
    for name in ("prepared.md", "unprepared-owner.md", "unprepared-worker.md", "guidance.md"):
        write(paper / "agentic-assets" / name, f"Synthetic {name} guidance.\n")


def destinations(export):
    manifest, _ = snapshot.validate_export(export)
    return {component["name"]: component["destination"] for component in manifest["components"]}


def without_watcher(export):
    """Make the roles source older than the Watcher role: no role folder and no bundle entry for it."""
    roles = (export / destinations(export)["qorqut-agentic"]
             / "src/qorqut_agentic/resources/defaults/roles/imported-roles")
    # The session role came after the Watcher: a source older than the Watcher has neither.
    for role in ("watcher", "session"):
        shutil.rmtree(roles / "native" / "roles" / role)
    bundle = roles / "agentic.yaml"
    data = yaml.safe_load(bundle.read_text())
    data["entries"] = [entry for entry in data["entries"]
                       if not entry["path"].startswith(("native/roles/watcher/", "native/roles/session/"))]
    bundle.write_text(yaml.safe_dump(data, sort_keys=False))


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
    # The built-in extension folders (OpenRouter, Slack, WhatsApp, Google, the email engine, Fastmail, treg) are not
    # under test here; the starts these tests make are lighter without them, as the runtime tests already do.
    builtins = root / destinations(root)["qorqut-code"] / "app" / "extensions"
    if builtins.is_dir():
        for child in builtins.iterdir():
            shutil.rmtree(child)
    return commit


def components(export):
    sources = destinations(export)
    return {name: (export / sources[source] / sub).resolve() for name, (source, sub) in COMPONENT_SOURCES.items()}


def temporary_root():
    return Path(tempfile.mkdtemp(dir=TEST_ROOT)).resolve()


def roles_of(inventory):
    return {binding["native_id"] for binding in inventory["bindings"]
            if binding["kind"] == "role" and binding["enabled"]}


def contract_extension(folder):
    """A valid contract extension of id content: a manifest, a README, and a plugin carrying its skill."""
    write(folder / "extension.yaml", json.dumps(MANIFEST, indent=2) + "\n")
    write(folder / "README.md", "The installed content extension.\n")
    write(folder / "plugin" / "plugin.yaml",
          "id: content\ntools: tools.yaml\nrules: rules.yaml\nconfig_schema: config.schema.json\nskills: []\n")
    for name in ("tools.yaml", "rules.yaml", "config.schema.json"):
        write(folder / "plugin" / name, "{}\n")
    write(folder / "plugin" / "skills" / "content" / "SKILL.md", skill("content"))
