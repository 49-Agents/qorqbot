import posixpath
import re
from types import SimpleNamespace

from qorqut.bootstrap import email_guidance
from qorqut.catalog.packages import parse_yaml, skill_file_problem, skill_metadata_problem
from qorqut_agentic.catalog import load_catalog
from qorqut_agentic.files import DiskSource, OverlaySource
from qorqut_operations.contracts import DomainError

from .layout_inspection import catalog_issues
from .support import ImportFailure, decoded, digest, relative

PREFERENCES_REF = "user-preferences/preferences"
PREFERENCES_ROOT = "user-preferences/SKILL.md"
PREFERENCES_FILES = ("user-preferences/agentic.yaml", PREFERENCES_ROOT)
FRONTMATTER = re.compile(r"\A---\r?\n(.*?)\r?\n---(?:\r?\n|$)", re.S)


def _invalid(message, path):
    return DomainError("validation_error", message, details={"path": path})


def check_change(layer, view, op):
    """Refuse an authoring operation that would leave the layer unusable. Call it under the layer's lock."""
    path, tree = op["path"], layer.catalog.ctx.tree
    current = tree.read(path)
    if (None if current is None else digest(current)) != op.get("expected_sha256"):
        return  # Authoring itself answers a stale or existing file with its conflict.
    after = None
    if op["op"] != "delete":
        after = decoded(op["content_base64"])
        _check_path(path)
    proposed = OverlaySource(DiskSource(tree), {path: after})
    if path in PREFERENCES_FILES:
        _check_preferences(proposed)
    if view is not None:
        _check_plugin_skills(view, proposed, path)


def _check_path(path):
    try:
        relative(path)
    except ImportFailure as error:
        raise _invalid(error.message, path) from error
    if path.count("/") >= 64:
        raise _invalid("The path is more than 64 names deep", path)


def _check_preferences(proposed):
    files = {PREFERENCES_ROOT: proposed.read(PREFERENCES_ROOT)} if PREFERENCES_ROOT in proposed.files else {}
    issues = catalog_issues(load_catalog(proposed), files, required_refs={PREFERENCES_REF: ("skill", PREFERENCES_ROOT)})
    issues = [issue for issue in issues if issue["entry_ref"] == PREFERENCES_REF or issue.get("package_id") == "user-preferences"]
    if issues:
        raise DomainError("validation_error", "User preferences must stay a non-empty skill at " + PREFERENCES_ROOT,
                          details={"issues": issues[:20]})


def _plugin_skills(view):
    """``(is an email skill, name, entry ref, package folder, entry path in it)`` of each bound plugin skill."""
    for (kind, native_id), binding in view._bindings.items():
        if kind != "plugin" or binding["template"]:
            continue
        email = email_guidance.is_package(SimpleNamespace(kind=kind, id=native_id))
        for skill in binding.get("skills", ()):
            ref = skill["canonical_entry"]
            yield (email, "qorqut-plugin-" + skill["native_skill_id"], ref, view._packages[ref.split("/", 1)[0]]["path"],
                   view._entries[ref]["path"])


def _check_plugin_skills(view, proposed, path):
    """Hold every bound plugin skill the change touches to the rules of a managed skill."""
    for email, name, ref, package, root in _plugin_skills(view):
        _check_plugin_skill(view if email else None, proposed, path, name, ref, package + "/agentic.yaml", f"{package}/{root}")


def _check_plugin_skill(email_view, proposed, path, name, ref, manifest, root):
    folder = posixpath.dirname(root) + "/"
    if path != manifest and not path.startswith(folder):
        return
    entry = load_catalog(proposed).entries.get(ref) if path == manifest else None
    if (root not in proposed.files
            or path == manifest and (entry is None or entry.kind != "skill" or entry.root_path != root)):
        raise _invalid(f"{name} must stay a skill at {root}", path)
    if path not in proposed.files:
        return  # Removing a resource is how a bad one is cleaned up.
    for item in sorted(proposed.files):
        if not item.startswith(folder) or item == manifest:
            continue
        data = proposed.read(item)
        if email_view is not None:
            data = _render_email(email_view, data, item)
        problem = skill_file_problem(item, data, in_skill=item[len(folder):])
        if not problem and item == root:
            problem = _metadata_problem(data, name, item)
        if problem:
            raise _invalid(problem, item)


def _render_email(view, data, path):
    try:
        return email_guidance.render(data, None, agentic_view=view)
    except UnicodeDecodeError as error:
        raise _invalid(f"Email skill file is not UTF-8: {path}", path) from error
    except DomainError as error:
        raise _invalid(error.message, path) from error


def _metadata_problem(data, name, path):
    try:
        match = FRONTMATTER.match(data.decode("utf-8"))
        return skill_metadata_problem(parse_yaml(match[1]) if match else None, name, path)
    except (DomainError, TypeError, UnicodeDecodeError):  # Not text, unreadable YAML, or a list where one value belongs.
        return f"Procedure-only skill has unsupported frontmatter: {path}"
