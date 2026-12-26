import re

from qorqut.catalog.packages import content_hash, skill_file_problem
from qorqut_agentic.errors import AgenticError
from qorqut_operations.contracts import DomainError

from .support import digest, encoded
from .view import _bytes, conflict

PREFIX = "scoped/skills/"
MAX_RULE_BYTES = 2048
MAX_TOTAL_BYTES = 320 * 1024
CLEANUP_KEY = "core/cleanup-workflow/qorqut-cleanup"
FRONTMATTER = re.compile(r"\A---\r?\n.*?\r?\n---(?:\r?\n|$)", re.S)
_PACKAGE = "user-preferences"
_CHANGED = "Managed instructions changed during projection"
# What ``insert`` writes between a skill's own text and the owner's preferences for it, around the skill's key.
BEFORE_KEY = f"\n\n## Owner preferences\nThe owner's preferences for this skill (user-preferences/{PREFIX}"
AFTER_KEY = (".md). Keep every required step, permission and Signoff above; if one conflicts with a step above, "
             "ask the owner.\n\n")


def native_key(view, kind, package_id, skill_id):
    """The key names the canonical entry's package, which may differ from the native one."""
    binding = view._bindings.get((kind, package_id)) or {}
    entries = [item["canonical_entry"] for item in binding.get("skills", ()) if item["native_skill_id"] == skill_id]
    if len(entries) != 1:
        raise DomainError("agentic_skill_unavailable", "Native skill has no unique canonical entry")
    return f"{kind}/{entries[0].split('/', 1)[0]}/{skill_id}"


def extension_key(extension_id, entry_id):
    return f"extension/{extension_id}/{entry_id}"


def _rule_resources(view):
    """``(path, size)`` of every file below the rule prefix, in path order."""
    return sorted((item["path"], item["size"]) for item in view.layer.catalog.read_entry(_PACKAGE + "/preferences")["resources"]
                  if item["path"].startswith(PREFIX))


def _read_rule_files(view, paths):
    catalog, found = view.layer.catalog, {}
    if batch := getattr(catalog, "read_resources", None):
        return batch(_PACKAGE, paths, max_bytes=MAX_RULE_BYTES)
    for path in paths:
        try:
            found[path] = catalog.read_resource(_PACKAGE, path, max_bytes=MAX_RULE_BYTES)
        except AgenticError as exc:
            found[path] = {"error": exc.to_dict()}
    return found


def _check(resource):
    """``(body, problem)`` of one read rule; exactly one of them is None."""
    if resource is None:
        return None, "Preferences could not be read"
    if resource.get("error") is not None:
        if resource["error"]["code"] == "revision_conflict":
            raise conflict(_CHANGED)
        return None, resource["error"]["message"]
    body = _bytes(resource)
    try:
        if not body.decode("utf-8").strip():
            return None, "Preferences are empty"
    except UnicodeDecodeError:
        return None, "Preferences are not UTF-8"
    if b"!`" in body:
        return None, "Executable skill substitutions are not supported"
    return body, None


def _evaluate(view, change=None):
    """``(rules, statuses, rows)``: the first two by key, for Markdown files only; ``rows`` has every file in path order.

    ``change`` is ``(path, bytes or None)``: judge as if that file held those bytes or were removed."""
    sizes, given = dict(_rule_resources(view)), {}
    if change is not None:
        path, body = change
        sizes.pop(path, None)
        if body is not None:
            sizes[path] = len(body)
            given[path] = {"encoding": "base64", "content": encoded(body), "sha256": digest(body)}
    paths = sorted(sizes)
    readable = [path for path in paths if path.endswith(".md") and sizes[path] <= MAX_RULE_BYTES]
    files = given
    if readable:
        files = {**_read_rule_files(view, [path for path in readable if path not in given]), **given}
    rules, statuses, used = {}, {}, 0
    for key, path in sorted((path[len(PREFIX):-3], path) for path in paths if path.endswith(".md")):
        size, status = sizes[path], "applied"
        body, reason = _check(files.get(path)) if size <= MAX_RULE_BYTES else (None, "Preferences exceed 2048 bytes")
        rules[key] = (body, reason, size, path)
        if reason:
            status = "invalid"
        elif used + size > MAX_TOTAL_BYTES:
            status, reason = "over_limit", f"All skill preferences together exceed {MAX_TOTAL_BYTES} bytes"
        else:
            used += size
        statuses[key] = {"key": key, "path": f"{_PACKAGE}/{path}", "bytes": size, "status": status, "reason": reason}
    rows = [dict(statuses[path[len(PREFIX):-3]]) if path.endswith(".md") else
            {"key": path[len(PREFIX):], "path": f"{_PACKAGE}/{path}", "bytes": sizes[path], "status": "invalid", "reason": "not_markdown"}
            for path in paths]
    return rules, statuses, rows


def candidate_statuses(view, key, body):
    """Every rule's status now, and as it would be if the rule of ``key`` held ``body`` (None: were removed)."""
    return _evaluate(view)[1], _evaluate(view, (f"{PREFIX}{key}.md", body))[1]


def read_rules(view):
    """``{key: (body, problem, size, path)}``; call inside the caller's catalogue snapshot."""
    return _evaluate(view)[0]


def evaluate(view):
    return _evaluate(view)[:2]


def insert(files, key, body):
    """``(files, {key, hash}, None)`` with the rule in SKILL.md, or ``(files, None, reason)`` with the files unchanged."""
    try:
        text = files["SKILL.md"].decode("utf-8")
        if not FRONTMATTER.match(text):
            return files, None, "Skill has no valid front matter"
        result = (text.rstrip() + BEFORE_KEY + key + AFTER_KEY + body.decode("utf-8").strip() + "\n").encode("utf-8")
        if problem := skill_file_problem("SKILL.md", result):
            return files, None, problem
        return {**files, "SKILL.md": result}, {"key": key, "hash": content_hash(body)}, None
    except (KeyError, TypeError, ValueError) as exc:
        return files, None, f"Cannot insert the preferences: {exc}"


def split_inserted(text, own):
    """``(key, preferences)`` when the skill ``text`` is its own text ``own`` followed by exactly what ``insert`` adds,
    else None."""
    if not text.startswith(own + BEFORE_KEY) or not text.endswith("\n"):
        return None
    key, found, preferences = text[len(own) + len(BEFORE_KEY):-1].partition(AFTER_KEY)
    return (key, preferences) if found and key and "\n" not in key else None


def known_skills(view):
    """The name agents see for each skill key of the installation's bindings and installed extensions."""
    known, catalog = {CLEANUP_KEY: "qorqut-cleanup"}, view.layer.catalog
    for (kind, native_id), binding in view._bindings.items():
        if kind not in {"role", "plugin"} or not binding["enabled"] or binding["template"]:
            continue
        for item in binding.get("skills", ()):
            try:
                name = (catalog.read_entry(item["canonical_entry"]).get("frontmatter") or {}).get("name")
            except AgenticError as exc:
                if exc.code == "revision_conflict":
                    raise conflict(_CHANGED) from exc
                continue
            if isinstance(name, str) and name:
                known[native_key(view, kind, native_id, item["native_skill_id"])] = name
    installed = {item.id for item in getattr(getattr(view, "extensions", None), "found", ())}
    offset, more = 0, bool(installed)
    while more:
        page = catalog.list(kinds=["skill"], include_unavailable=True, include_inapplicable=True, limit=1000, offset=offset)
        for entry in page["entries"]:
            source, name = entry.get("source") or {}, entry["entry_id"]
            if source.get("kind") == "extension" and source.get("extension") in installed:
                known[extension_key(source["extension"], name)] = "qorqut-plugin-" + name
        offset, more = offset + len(page["entries"]), page["truncated"]
    return known


def rules_status(view):
    def read():
        rules, _, rows = _evaluate(view)
        known = known_skills(view)
        for row in rows:
            if row["status"] == "applied" and row["key"] not in known:
                row.update(status="unknown_skill", reason="No installed skill has this key")
        return {"rules": rows, "skills": [{"key": key, "name": name, "has_rule": key in rules}
                                          for key, name in sorted(known.items())]}
    return view.consistent(read)


def apply_rules(view, skills):
    """``{key: (files, meta or None)}`` for the skills' files with their applied rules, and every rule's status."""
    rules, statuses = evaluate(view)
    output = {}
    for key, files in skills.items():
        meta = None
        if statuses.get(key, {}).get("status") == "applied":
            files, meta, problem = insert(files, key, rules[key][0])
            if problem:
                statuses[key] = {**statuses[key], "status": "invalid", "reason": problem}
        output[key] = (files, meta)
    return output, statuses
