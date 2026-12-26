from __future__ import annotations

import base64
from pathlib import Path

from qorqut_agentic.catalog import MANIFEST_NAME, bundle_digest
from qorqut_agentic.layout import import_dir
from qorqut_agentic.util import dump_yaml, load_yaml, sha256_hex, split_frontmatter

from qorqut.extension_contract import ContractError

OWNER = "extension"


def package_id(ext_id):
    return ext_id


def native(manifest):
    return {"owner": OWNER, "extension": manifest.id}


def snapshot(folder, manifest):
    """An import_package snapshot, or None without a plugin part."""
    plugin = Path(folder) / "plugin"
    if plugin.is_symlink():
        raise ContractError("`plugin/` is a symbolic link.")
    if not plugin.is_dir():
        return None

    def relative(path):
        return path.relative_to(plugin).as_posix()

    paths = sorted(plugin.rglob("*"))
    links = [relative(path) for path in paths if path.is_symlink()]
    if links:
        raise ContractError(f"The plugin part holds a symbolic link: plugin/{links[0]}.")
    files = {relative(path): path.read_bytes() for path in paths if path.is_file()}
    if MANIFEST_NAME in files:
        raise ContractError(f"The plugin part holds its own {MANIFEST_NAME}, which Qorqbot writes itself.")
    entries = []
    skills, workflows = plugin / "skills", plugin / "workflows"
    if skills.is_dir():
        for item in sorted(skills.iterdir()):
            if item.is_dir():
                path = item / "SKILL.md"
                meta, problem = split_frontmatter(path.read_text(encoding="utf-8"))
                if problem or not isinstance(meta, dict):
                    raise ContractError(f"The skill {item.name!r} has no usable front matter in SKILL.md.")
                entries.append({"id": item.name, "kind": "skill", "description": meta.get("description"),
                                "when_to_use": meta.get("read_for"), "path": relative(path)})
    if workflows.is_dir():
        for path in sorted(workflows.rglob("*.yaml")):
            if path.is_file():
                data = load_yaml(path.read_text(encoding="utf-8"))
                description = data.get("description") if isinstance(data, dict) else None
                entries.append({"id": path.stem, "kind": "workflow", "description": description,
                                "when_to_use": description, "path": relative(path)})
    files[MANIFEST_NAME] = dump_yaml({
        "schema_version": 1, "id": package_id(manifest.id), "name": manifest.name, "description": manifest.summary,
        "source": {"kind": OWNER, "extension": manifest.id, "version": manifest.version, "delivery": manifest.delivery},
        "native": native(manifest), "entries": entries}).encode("utf-8")
    return {"files": [{"path": path, "content_base64": base64.b64encode(data).decode("ascii")}
                      for path, data in sorted(files.items())]}


def _contents(snap, prefix=""):
    for item in snap["files"]:
        yield prefix + item["path"], sha256_hex(base64.b64decode(item["content_base64"]))


def digest(snap):
    """Equals the layer's `snapshot_digest`."""
    return bundle_digest(_contents(snap))


def revision(package, snap):
    return bundle_digest(_contents(snap, f"{import_dir(package)}/"))
