"""Owner-authored rules projected into managed skills from the agentic catalogue."""

import base64
import hashlib
import re

from qorqut_agentic.errors import AgenticError
from qorqut_operations.contracts import DomainError

from qorqut.catalog.packages import content_hash, skill_file_problem
from .view import _bytes


PREFIX = "scoped/skills/"
MAX_RULE_BYTES = 2048
MAX_TOTAL_BYTES = 320 * 1024
CLEANUP_KEY = "core/cleanup-workflow/qorqut-cleanup"
FRONTMATTER = re.compile(r"\A---\r?\n.*?\r?\n---(?:\r?\n|$)", re.S)
# What ``insert`` writes between a skill's own text and the owner's preferences for it, around the skill's key.
BEFORE_KEY = f"\n\n## Owner preferences\nThe owner's preferences for this skill (user-preferences/{PREFIX}"
AFTER_KEY = (".md). Keep every required step, permission and Signoff above; if one conflicts with a step above, "
             "ask the owner.\n\n")


def native_key(view, kind, package_id, skill_id):
    """Use the canonical entry's package, which may differ from the native package."""
    binding = view._bindings.get((kind, package_id)) or {}
    matches = [item for item in binding.get("skills", ()) if item["native_skill_id"] == skill_id]
    if len(matches) != 1:
        raise DomainError("agentic_skill_unavailable", "Native skill has no unique canonical entry")
    return "/".join((kind, matches[0]["canonical_entry"].split("/", 1)[0], skill_id))


def extension_key(extension_id, entry_id):
    return "/".join(("extension", extension_id, entry_id))


def _rule_resources(view):
    """Every resource under the rule prefix with its size, in path order."""
    entry = view.layer.catalog.read_entry("user-preferences/preferences")
    resources = [(resource["path"], resource["size"]) for resource in entry["resources"]
                 if resource["path"].startswith(PREFIX)]
    return sorted(resources, key=lambda item: item[0])


def _read_rule_files(view, paths):
    """Read eligible rule files in one verified batch, or one by one when a catalog has no batch read."""
    catalog = view.layer.catalog
    reader = getattr(catalog, "read_resources", None)
    if reader is not None:
        return reader("user-preferences", paths, max_bytes=MAX_RULE_BYTES)
    found = {}
    for path in paths:
        try:
            found[path] = catalog.read_resource("user-preferences", path, max_bytes=MAX_RULE_BYTES)
        except AgenticError as exc:
            found[path] = {"error": {"code": exc.code, "message": exc.message, "details": exc.details}}
    return found


def _evaluate(view, change=None):
    """Classify every rule resource, applying the global size cap to exact Markdown rules in key order.

    ``change`` is ``(resource path, bytes or None)``: classify as if that one file held those bytes, or were removed."""
    resources = _rule_resources(view)
    given = {}
    if change is not None:
        changed, body = change
        resources = [item for item in resources if item[0] != changed]
        if body is not None:
            resources = sorted([*resources, (changed, len(body))])
            given[changed] = {"encoding": "base64", "content": base64.b64encode(body).decode("ascii"),
                              "sha256": hashlib.sha256(body).hexdigest()}
    found, sizes, pending = {}, {}, []
    for path, size in resources:
        if not path.endswith(".md"):
            continue
        key = path[len(PREFIX):-3]
        sizes[key] = size
        if size > MAX_RULE_BYTES:
            found[key] = (None, "Preferences exceed 2048 bytes", size, path)
        else:
            pending.append(path)
    if pending:
        files = {**_read_rule_files(view, [path for path in pending if path not in given]), **given}
        for path in pending:
            key = path[len(PREFIX):-3]
            size = sizes[key]
            result = files.get(path)
            if result is None:
                found[key] = (None, "Preferences could not be read", size, path)
                continue
            error = result.get("error")
            if error is not None:
                if error["code"] == "revision_conflict":
                    raise DomainError("agentic_revision_conflict", "Managed instructions changed during projection", retryable=True)
                found[key] = (None, error["message"], size, path)
                continue
            try:
                body = _bytes(result)
                text = body.decode("utf-8")
                if not text.strip():
                    found[key] = (None, "Preferences are empty", size, path)
                elif b"!`" in body:
                    found[key] = (None, "Executable skill substitutions are not supported", size, path)
                else:
                    found[key] = (body, None, size, path)
            except UnicodeDecodeError:
                found[key] = (None, "Preferences are not UTF-8", size, path)
    statuses, used = {}, 0
    for key, (body, problem, size, path) in sorted(found.items()):
        if problem:
            status, reason = "invalid", problem
        elif used + size > MAX_TOTAL_BYTES:
            status, reason = "over_limit", f"All skill preferences together exceed {MAX_TOTAL_BYTES} bytes"
        else:
            status, reason = "applied", None
            used += size
        statuses[key] = {"key": key, "path": "user-preferences/" + path, "bytes": size,
                         "status": status, "reason": reason}
    rows = []
    for path, size in resources:
        if path.endswith(".md"):
            rows.append(dict(statuses[path[len(PREFIX):-3]]))
        else:
            rows.append({"key": path[len(PREFIX):], "path": "user-preferences/" + path, "bytes": size,
                         "status": "invalid", "reason": "not_markdown"})
    return found, statuses, rows


def candidate_statuses(view, key, body):
    """Every rule's status as it is, and as it would be if the rule of ``key`` held ``body`` (None: were removed)."""
    return _evaluate(view)[1], _evaluate(view, (PREFIX + key + ".md", body))[1]


def read_rules(view):
    """Read exact lowercase ``<key>.md`` rule files within the caller's catalogue snapshot."""
    rules, _, _ = _evaluate(view)
    return rules


def insert(files, key, body):
    """Return augmented files and metadata, or the original files and a reason."""
    try:
        text = files["SKILL.md"].decode("utf-8")
        if not FRONTMATTER.match(text):
            return files, None, "Skill has no valid front matter"
        result = (text.rstrip() + BEFORE_KEY + key + AFTER_KEY + body.decode("utf-8").strip() + "\n").encode("utf-8")
        problem = skill_file_problem("SKILL.md", result)
        if problem:
            return files, None, problem
        return {**files, "SKILL.md": result}, {"key": key, "hash": content_hash(body)}, None
    except (KeyError, UnicodeError, TypeError, ValueError) as exc:
        return files, None, f"Cannot insert the preferences: {exc}"


def split_inserted(text, own):
    """``(key, preferences)`` when the skill ``text`` is its own text ``own`` followed by exactly what ``insert`` adds,
    else None."""
    if not text.startswith(own + BEFORE_KEY) or not text.endswith("\n"):
        return None
    key, found, preferences = text[len(own) + len(BEFORE_KEY):-1].partition(AFTER_KEY)
    return (key, preferences) if found and key and "\n" not in key else None


def known_skills(view):
    """Installation skill keys and the names agents see, from bindings and installed extensions."""
    known = {CLEANUP_KEY: "qorqut-cleanup"}
    for (kind, native_id), binding in view._bindings.items():
        if kind not in {"role", "plugin"} or not binding["enabled"] or binding["template"]:
            continue
        for item in binding.get("skills", ()):
            try:
                entry = view.layer.catalog.read_entry(item["canonical_entry"])
                name = (entry.get("frontmatter") or {}).get("name")
                if isinstance(name, str) and name:
                    known[native_key(view, kind, native_id, item["native_skill_id"])] = name
            except AgenticError as exc:
                if exc.code == "revision_conflict":
                    raise DomainError("agentic_revision_conflict", "Managed instructions changed during projection", retryable=True) from exc
    extensions = getattr(view, "extensions", None)
    installed = {item.id for item in getattr(extensions, "found", ())}
    offset = 0
    while installed:
        page = view.layer.catalog.list(kinds=["skill"], include_unavailable=True, include_inapplicable=True,
                                       limit=1000, offset=offset)
        for entry in page["entries"]:
            source = entry.get("source") or {}
            ext_id = source.get("extension")
            if source.get("kind") == "extension" and ext_id in installed:
                known[extension_key(ext_id, entry["entry_id"])] = "qorqut-plugin-" + entry["entry_id"]
        if not page["truncated"]:
            break
        offset += len(page["entries"])
    return known


def evaluate(view):
    """Classify all exact Markdown rule files once, applying the global size cap in key order."""
    rules, statuses, _ = _evaluate(view)
    return rules, statuses


def rules_status(view):
    """List every rule resource by actual path and each known key in the same verified catalogue snapshot."""
    def read():
        rules, _, rows = _evaluate(view)
        known = known_skills(view)
        for row in rows:
            if row["status"] == "applied" and row["key"] not in known:
                row.update(status="unknown_skill", reason="No installed skill has this key")
        return {"rules": rows,
                "skills": [{"key": key, "name": name, "has_rule": key in rules}
                           for key, name in sorted(known.items())]}
    return view.consistent(read)


def apply_rules(view, skills):
    """Apply globally accepted rules to the agent's selected skills."""
    rules, statuses = evaluate(view)
    output = {}
    for key, files in skills.items():
        if key not in statuses or statuses[key]["status"] != "applied":
            output[key] = (files, None)
            continue
        changed, meta, problem = insert(files, key, rules[key][0])
        output[key] = (changed, meta)
        if problem:
            statuses[key] = {**statuses[key], "status": "invalid", "reason": problem}
    return output, statuses
