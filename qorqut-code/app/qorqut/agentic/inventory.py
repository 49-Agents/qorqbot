import ast
from copy import deepcopy
from functools import cache
import json
import posixpath
import re
from urllib.parse import unquote, urlsplit

from qorqut import source_snapshot
from qorqut_agentic.behavior import sources as instruction_sources
from qorqut_operations.contracts import DomainError

from .support import (ImportFailure, Source, absolute, canonical, decoded, digest, encoded, identifier, read_yaml, relative)
from .text import INDEX_PATHS, parse_index, render_text

SOURCE_IDS = {"host", "roles", "email", "content", "content-library", "paper", "fastmail", "telegram", "whatsapp"}
ROLE_IDS = ("ordubashy", "global-worker", "session", "learning-applier", "watcher")
# Sources recorded by older bindings lack these roles, and their inventories have to be derived again unchanged.
LATER_ROLE_IDS = frozenset({"watcher", "session", "global-worker"})
CONTENT_SKILLS = ("content-creation", "content-foundations", "content-gallery",
                  "content-demand-thinking", "pull-framework", "pull-framework-content")
HOST_PYTHON = ("agents/role_workflow.py", "agents/cleanup_workflow.py", "agents/context.py", "agents/engineering.py",
               "inbox/defaults.py", "bootstrap/email_guidance.py")
_AREAS = {"imported-roles": "roles", "overseer-role-skills": "overseer",
          **dict.fromkeys(("imported-role-skills", "imported-host-builtins", "imported-host-builtins-templates",
                           "runtime-instructions", "tool-instructions"), "operations")}
_EMAIL_HOME = "EMAIL_MANAGEMENT_HOME"
_EMAIL_MODULE = "/bootstrap/email_guidance.py"
_EMAIL_RENDER = '''text = body.decode("utf-8", "strict")
parameters = ("EMAIL_MANAGEMENT_HOME",) if PLACEHOLDER in text else ()
values = {"EMAIL_MANAGEMENT_HOME": str(home(paths, agentic_view=agentic_view))} if parameters else {}
return render_text(text, parameters, values).encode("utf-8")'''
_SNAPSHOT = "native/provenance-snapshot/"
_PENDING = "pending_host_composition"
_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)


def package_area(package_id):
    return _AREAS.get(package_id, "plugins")


def package_path(package_id):
    identifier(package_id)
    return package_id if package_id == "user-preferences" else f"{package_area(package_id)}/{package_id}"


def is_preferences(entries, files=("SKILL.md",)):
    """Whether these are the entries (and files) of the user-preferences package, which holds one fixed skill."""
    return (len(entries) == 1 and isinstance(entries[0], dict) and "SKILL.md" in files
            and [entries[0].get(key) for key in ("id", "kind", "path")] == ["preferences", "skill", "SKILL.md"])


def same_entries(entries, package):
    supplied = {(entry.get("id"), entry.get("kind"), entry.get("path")) for entry in entries}
    return len(supplied) == len(entries) and supplied == {(e["id"], e["kind"], e["path"]) for e in package["entries"]}


def _renamed(path, old, new):
    return path.replace(f"app/{old}/", f"app/{new}/", 1)


def _calls(tree, *names):
    return [node for node in ast.walk(tree) if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in names]


def _constant(node, value):
    return isinstance(node, ast.Constant) and node.value == value


def _renders(call, source_id, parameters):
    """Whether this ``render``/``bundled`` call names the source and passes exactly the declared parameters."""
    return (len(call.args) == (3 if call.func.id == "render" else 2) and _constant(call.args[-2], source_id)
            and {keyword.arg for keyword in call.keywords} == set(parameters))


def _targets(node):
    return node.targets if isinstance(node, ast.Assign) else [node.target]


def _literal(node):
    try:
        return ast.literal_eval(node)
    except (ValueError, TypeError):
        return None


def _keyword_only(function):
    return {argument.arg for argument in function.args.kwonlyargs}


def _ids(tree):
    return {id(node) for node in ast.walk(tree)}


def _refs(package):
    return [f"{package['id']}/{entry['id']}" for entry in package["entries"]]


class Inventory:
    # Both are set only to replay a retained update, whose inventory still used what is retired now.
    include_retired_aliases = False
    include_retired_builtin_skills = False

    def __init__(self, *, relocated_instructions=True, host_package="qorqut"):
        if host_package not in {"bazarlyk", "qorqut"}:
            raise ValueError("Unknown host package")
        self.host_package, self.relocated_instructions = host_package, relocated_instructions
        self.sources, self.packages, self.native_ids, self.declarations, self.composition = {}, {}, {}, {}, {}
        self.bindings, self.diagnostics, self.assets = [], [], []

    def supplier(self, source, path):
        """The source and path that really hold ``path`` of ``source``: relocated instructions live in ``roles``."""
        if not self.relocated_instructions:
            return source, path
        host = source.id == "host"
        target = instruction_sources.location(source.id, _renamed(path, "bazarlyk", "qorqut") if host else path)
        if target is None:
            return source, path
        if "roles" not in self.sources:
            raise ImportFailure("missing_source", "Agentic instruction sources are required")
        return self.sources["roles"], _renamed(target, "qorqut", self.host_package) if host else target

    def read(self, source, path):
        supplier, target = self.supplier(source, path)
        body = supplier.read(target)
        source.classified.add(path)
        return body

    def exists(self, source, path):
        if not self.relocated_instructions:
            return source.exists(path)
        supplier, target = self.supplier(source, path)
        return bool(self.alias_paths(source.id, path)) or supplier.exists(target)

    def alias_paths(self, source_id, root):
        old_host = source_id == "host" and self.host_package == "bazarlyk"
        found = instruction_sources.paths(source_id, _renamed(root, "bazarlyk", "qorqut") if old_host else root,
                                          include_retired=self.include_retired_aliases)
        return tuple(_renamed(path, "qorqut", "bazarlyk") for path in found) if old_host else found

    def source_paths(self, source, root, **options):
        aliases = self.alias_paths(source.id, root) if self.relocated_instructions else ()
        if self.relocated_instructions and root and not source.exists(root) and aliases:
            return sorted(aliases)
        return sorted({*source.tree(root, **options), *aliases})

    def attempt(self, source, function, *args, **kwargs):
        try:
            return function(*args, **kwargs)
        except ImportFailure as exc:
            source.issue(exc.code, exc.message, **exc.details)
        except (UnicodeError, SyntaxError) as exc:
            source.issue("invalid_source", "Source declaration is not valid UTF-8/Python", reason=str(exc))

    def package(self, package_id, owner, enabled):
        if package_id not in self.packages:
            self.packages[package_id] = {
                "id": package_id, "path": package_path(package_id), "name": package_id,
                "description": f"Offline native assets for {owner}; metadata is not authority.",
                "native": {"owner": owner, "enabled": enabled, "offline_only": True}, "entries": [], "files": {}}
        return self.packages[package_id]

    def put(self, source, package, path, *, kind="resource", template=False, destination=None, data=None,
            symbol=None, line=None, status="preserved"):
        body = self.read(source, path) if data is None else data
        destination = relative(destination or "native/" + path)
        sha = digest(body)
        if package["files"].get(destination, {"sha256": sha})["sha256"] != sha:
            raise ImportFailure("duplicate_destination", "Different assets have the same destination", path=path)
        supplier, target = self.supplier(source, path)
        provenance = {"source_id": supplier.id, "path": target, "commit": supplier.commit,
                      "source_sha256": supplier.used.get(target, sha), "symbol": symbol, "line": line}
        row = {**provenance, "sha256": sha, "destination": f"{package['path']}/{destination}", "package_id": package["id"],
               "kind": kind, "native_owner": source.owner, "template": template,
               "enabled": package["native"]["enabled"] and not template, "status": status}
        if supplier is not source:
            row["native_source"] = {"source_id": source.id, "path": path}
        same = ("destination", "source_id", "path")
        known = next((item for item in self.assets if all(item[key] == row[key] for key in same)), None)
        if known is None:
            self.assets.append(row)
        elif kind != "resource":
            known.update(row)
        package["files"][destination] = {"content_base64": encoded(body), "sha256": sha, "provenance": provenance}
        return destination

    def entry(self, source, package, path, kind="skill", *, template=False, entry_id=None, **kwargs):
        destination = self.put(source, package, path, kind=kind, template=template, **kwargs)
        for known in package["entries"]:
            if known["path"] == destination:
                return f"{package['id']}/{known['id']}"
        description = f"Native {kind}: {path}"
        if kind == "skill" and not template:
            try:
                text = decoded(package["files"][destination]["content_base64"]).decode("utf-8")
            except UnicodeError as exc:
                raise ImportFailure("invalid_skill", "SKILL.md must be UTF-8", path=path) from exc
            if text.startswith("---\n"):
                head, closed, _ = text.partition("\n---")
                if not closed:
                    raise ImportFailure("invalid_frontmatter", "Unclosed SKILL.md frontmatter", path=path)
                stated = read_yaml(head[4:].encode()).get("description")
                if isinstance(stated, str) and stated.strip():
                    description = stated
        entry_id = identifier(entry_id or "asset-" + digest(destination.encode())[:20])
        package["entries"].append({
            "id": entry_id, "kind": "template" if template else kind, "path": destination,
            "description": description, "when_to_use": description,
            "native": {"source_id": source.id, "owner": source.owner, "template": template,
                       "enabled": package["native"]["enabled"] and not template}})
        return f"{package['id']}/{entry_id}"

    def tree(self, source, package, root, *, template=False, destination_prefix="native/", advertise=True):
        """Put every file below ``root``; the refs of the advertised skills by source path."""
        refs = {}
        for path in self.source_paths(source, root, root_resources=not root):
            options = {"template": template, "destination": destination_prefix + path}
            if advertise and posixpath.basename(path) == "SKILL.md":
                refs[path] = self.entry(source, package, path, **options)
            else:
                self.put(source, package, path, **options)
        return refs

    def binding(self, source, native_id, package, refs, *, kind, template=False, **extra):
        identity = (source.id, package["id"])
        if self.native_ids.get((kind, native_id), identity) != identity:
            source.issue("duplicate_native_id", "Native ID has incompatible owners", native_id=native_id)
        self.native_ids[kind, native_id] = identity
        self.bindings.append({
            "kind": kind, "native_id": native_id, "source_id": source.id, "owner": source.owner, "package_id": package["id"],
            "entry_refs": sorted(set(refs)), "enabled": package["native"]["enabled"] and not template,
            "template": template, **extra})

    def native_manifest(self, source, package, path, *, base="", template=False, role=False, canonical=None):
        body = self.read(source, path)
        manifest = read_yaml(body)
        native_id = identifier(manifest.get("id"))
        self.put(source, package, path, data=body, kind="manifest", template=template)

        def located(value):
            return relative(posixpath.join(base, relative(value)))

        refs, bound = [], {}
        if role:
            refs.append(self.entry(source, package, located(manifest.get("brief")), "instruction"))
        else:
            for field in ("tools", "rules", "config_schema"):
                self.put(source, package, located(manifest.get(field)), kind="metadata", template=template)
        skills = manifest.get("skills", [])
        if not isinstance(skills, list):
            raise ImportFailure("invalid_manifest", "skills must be a list", path=path)
        for skill in skills:
            if not isinstance(skill, dict):
                raise ImportFailure("invalid_manifest", "skill must be a mapping", path=path)
            skill_id, skill_path = identifier(skill.get("id")), located(skill.get("path"))
            if skill_id in bound:
                raise ImportFailure("duplicate_native_id", "Duplicate skill ID within native manifest", path=path)
            if posixpath.basename(skill_path) != "SKILL.md":
                raise ImportFailure("invalid_manifest", "Native skill path must end in SKILL.md", path=skill_path)
            folder, extra = posixpath.dirname(skill_path), {}
            if canonical is None:
                ref = self.tree(source, package, folder, template=template)[skill_path]
            else:
                # The adapted skill stays the only active one; the original is kept beside it as a snapshot.
                target = f"native/skills/{skill_id}/SKILL.md"
                if target not in canonical["files"]:
                    raise ImportFailure("missing_canonical_skill", "Native content skill has no adapted entry", path=skill_path)
                original = self.read(source, skill_path)
                ref = next(f"{canonical['id']}/{entry['id']}" for entry in canonical["entries"] if entry["path"] == target)
                self.tree(source, package, folder, advertise=False, destination_prefix=_SNAPSHOT)
                extra = {"original_sha256": digest(original), "canonical_sha256": canonical["files"][target]["sha256"],
                         "adaptation": "qorqut-content/PROVENANCE.md", "snapshot_only": True,
                         "provenance_snapshot": _SNAPSHOT + skill_path}
            refs.append(ref)
            bound[skill_id] = {"native_skill_id": skill_id, "canonical_entry": ref, **extra}
        self.binding(source, native_id, package, refs, kind="role" if role else "plugin", template=template,
                     manifest_path=path, skills=list(bound.values()))
        return refs

    def declared(self, source, package, index_path, source_paths):
        """Import the indexed Markdown fragments, each proven by an exact renderer call at its declared source site."""
        if not self.exists(source, index_path):
            return
        self.put(source, package, index_path, kind="metadata")
        index = self.read(source, index_path)
        entries = parse_index(index)
        relocated = json.loads(index)["schema_version"] == 2
        folder = posixpath.dirname(index_path)

        @cache
        def parsed(raw):
            return ast.parse(raw.decode("utf-8"))

        @cache
        def renderers(raw, symbol):
            nodes = [parsed(raw)]
            for part in symbol.split("."):
                nodes = [node for parent in nodes for node in getattr(parent, "body", [])
                         if isinstance(node, (*_FUNCTIONS, ast.ClassDef)) and node.name == part
                         or isinstance(node, (ast.Assign, ast.AnnAssign))
                         and any(isinstance(target, ast.Name) and target.id == part for target in _targets(node))]
            return [call for node in nodes for call in _calls(node, "render", "bundled")
                    if len(call.args) >= 2 and isinstance(call.args[-1], ast.Constant)]

        for entry in entries:
            path, site, parameters = entry["path"], entry["source_site"], entry["parameters"]
            if relocated and instruction_sources.location(source.id, path) is None:
                raise ImportFailure("invalid_text_index", "Agentic-supplied declaration has no canonical source alias", path=path)
            source_path, symbol = site.split(":")
            if not path.startswith(folder + "/") or source_path not in source_paths:
                raise ImportFailure("invalid_text_index", "Declaration is outside the bounded source contract", path=path, source_site=site)
            text = self.read(source, path).decode("utf-8")
            try:
                render_text(text, parameters, dict.fromkeys(parameters, ""))
            except DomainError as exc:
                raise ImportFailure("invalid_text_index", exc.message, path=path) from exc
            raw = self.read(source, source_path)
            calls = [call for call in renderers(raw, symbol) if call.args[-1].value == path]
            if not calls or not all(_renders(call, source.id, parameters) for call in calls):
                raise ImportFailure("unresolved_source_site", "No exact renderer call with declared parameters at source_site", path=path, source_site=site)
            self.entry(source, package, path, "instruction", entry_id=entry["id"])
            native, lines, sha = {"source_id": source.id, "path": path}, sorted(call.lineno for call in calls), digest(raw)
            row = next(asset for asset in self.assets
                       if (asset.get("native_source") or {key: asset[key] for key in native}) == native)
            row.update(parameters=parameters, source_site=site, source_site_sha256=sha, source_site_lines=lines)
            self.declarations[source.id, path] = entry
            self._compose(source, source_path, asset_path=path, parameters=parameters, source_site=site, lines=lines, source_sha256=sha)
        indexed = {entry["path"] for entry in entries}
        for path in self.source_paths(source, folder):
            if path.endswith(".md") and path not in indexed:
                source.issue("undeclared_instruction", "Markdown fragment is absent from its index", path=path)

    def _compose(self, source, path, **contract):
        self.composition.setdefault((source.id, path), []).append(contract)

    def _declared_calls(self, source, path, tree):
        """The ids of all nodes inside declared renderer calls, and a pending record for every other renderer call."""
        covered, unresolved = set(), []
        if not path.endswith(_EMAIL_MODULE):  # Its byte renderer has its own contract, see email_composition.
            for call in _calls(tree, "render", "bundled"):
                last = call.args[-1] if call.args else None
                declaration = self.declarations.get((source.id, last.value)) if isinstance(last, ast.Constant) else None
                if declaration is not None and _renders(call, source.id, declaration["parameters"]):
                    covered |= _ids(call)
                else:
                    unresolved.append({"line": call.lineno, "status": _PENDING, "reason": "undeclared renderer call"})
        return covered, unresolved

    def builtin_skill_composition(self, source, package, path, tree):
        agents = f"app/{self.host_package}/agents/"
        skills = {agents + "cleanup_workflow.py": agents + "skills/cleanup/SKILL.md"}
        if self.include_retired_builtin_skills:
            skills[agents + "role_workflow.py"] = agents + "skills/role/SKILL.md"
        functions = {node.name: node for node in tree.body if isinstance(node, ast.FunctionDef)}
        if path not in skills or "skill_files" not in functions:
            return
        skill = skills[path]
        lines = [call.lineno for call in _calls(functions["skill_files"], "read_resource")
                 if len(call.args) == 3 and ast.unparse(call.args[0]) == "agentic_view"
                 and _constant(call.args[1], "host") and _constant(call.args[2], skill)]
        if (not lines or "native/" + skill not in package["files"]
                or not all(name in functions and "agentic_view" in _keyword_only(functions[name])
                           for name in ("skill_files", "skill_metadata"))):
            source.issue(_PENDING, "Built-in skill lacks its managed resource contract", path=path, severity="pending")
            return
        self._compose(source, path, asset_path=skill, parameters=[], source_site=path + ":skill_files", lines=lines,
                      source_sha256=digest(self.read(source, path)))

    def email_guide(self, source, package, root):
        """Import the email guide from the supplied ``root``, or from the package's own factory template when None."""
        from qorqut.bootstrap import email_guidance

        if root is not None:
            required, prefix = set(email_guidance.GUIDE_FILES), ""
            source = Source("email-guidance", root, source.owner, source.enabled, self.diagnostics)
            self.sources[source.id] = source
            files = self.source_paths(source, "", root_resources=True)
        else:
            version = read_yaml(self.read(source, "plugin.yaml")).get("version")
            required, prefix = email_guidance.template_files(version), "skills/email-management/instance-template/"
            if required is None:
                raise ImportFailure("unsupported_email_guidance", "Email Management package version has no known factory template",
                                    version=str(version))
            files = [prefix + name for name in sorted(required)]
        missing = set(required) - {path.removeprefix(prefix) for path in files}
        if missing:
            raise ImportFailure("missing_email_guidance", "Offline email guide lacks required files", missing=sorted(missing))
        if len(files) > 2048:
            raise ImportFailure("oversized_resource", "Offline email guide has too many resources")
        size = 0
        for path in files:
            name, data = path.removeprefix(prefix), self.read(source, path)
            size += len(data)
            if size > 64 * 1024 * 1024:
                raise ImportFailure("oversized_resource", "Offline email guide exceeds 64 MiB")
            if path.endswith(".md"):
                try:
                    text = data.decode("utf-8")
                    values = {_EMAIL_HOME: ""} if "{{%s}}" % _EMAIL_HOME in text else {}
                    render_text(text, values, values)
                except (UnicodeError, DomainError) as exc:
                    raise ImportFailure("invalid_email_guidance", "Offline email guidance has invalid text/placeholders", path=path) from exc
            options = {"destination": "guidance/email/" + name, "data": data,
                       "symbol": "email-guidance" if source.id == "email" else None}
            if name == "SKILL.md":
                self.entry(source, package, path, "instruction", entry_id="email-guidance", **options)
            else:
                self.put(source, package, path, **options)

    def email_composition(self, source, path, tree):
        """Whether the module declares and implements the one email rendering contract; its code is only compared."""
        expected = {"schema_version": 1, "parameters": [_EMAIL_HOME], "discovery_source": "skills/email-management/SKILL.md",
                    "canonical_package": "imported-email-management", "canonical_path": "guidance/email/SKILL.md"}
        declared = [node.value for node in tree.body if isinstance(node, ast.Assign)
                    and any(isinstance(target, ast.Name) and target.id == "EMAIL_COMPOSITION" for target in node.targets)]
        functions = {node.name: node for node in tree.body if isinstance(node, ast.FunctionDef)}
        if (len(declared) != 1 or _literal(declared[0]) != expected
                or not all(name in functions and "agentic_view" in _keyword_only(functions[name])
                           for name in ("render", "home", "skill_files"))):
            return False
        body, home = functions["render"].body, list(ast.walk(functions["home"]))
        if isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
            body = body[1:]
        lookups = [[argument.value for argument in node.args if isinstance(argument, ast.Constant)] for node in home
                   if isinstance(node, ast.Call) and ast.unparse(node.func) == "agentic_view.layer.catalog.read_resource"]
        returns = [ast.unparse(node.value) if node.value else None for node in home if isinstance(node, ast.Return)]
        if ([ast.dump(node) for node in body] != [ast.dump(node) for node in ast.parse(_EMAIL_RENDER).body]
                or [expected["canonical_package"], expected["canonical_path"]] not in lookups
                or returns != ["Path(agentic_view.layer.root) / Path(root_path).parent"] or "email" not in self.sources):
            return False
        try:
            discovery = self.read(self.sources["email"], expected["discovery_source"]).decode("utf-8")
            render_text(discovery, [_EMAIL_HOME], {_EMAIL_HOME: ""})
        except (UnicodeError, DomainError, ImportFailure):
            return False
        self.composition[source.id, path] = [{**expected, "source_sha256": digest(self.read(source, path)),
                                              "status": "declared_email_composition"}]
        return True

    def isolate_templates(self):
        """Move templates and provenance snapshots of each package into its inactive ``-templates`` package."""
        for package in list(self.packages.values()):
            package_id, root = package["id"], package["path"] + "/"
            rows = [row for row in self.assets if row["package_id"] == package_id
                    and (row["template"] or "/" + _SNAPSHOT in row["destination"])]
            if not rows:
                continue
            inactive = self.package(package_id + "-templates", package["native"]["owner"], False)
            moved = {row["destination"].removeprefix(root) for row in rows}
            for path in moved:
                inactive["files"][path] = package["files"].pop(path)
            retained, refs = [], {}
            for entry in package["entries"]:
                if entry["path"] not in moved:
                    retained.append(entry)
                    continue
                entry["native"].update(template=True, enabled=False)
                entry["kind"] = "template"
                inactive["entries"].append(entry)
                refs[f"{package_id}/{entry['id']}"] = f"{inactive['id']}/{entry['id']}"
            package["entries"] = retained
            for row in rows:
                row.update(package_id=inactive["id"], enabled=False, template=True,
                           destination=row["destination"].replace(root, inactive["path"] + "/", 1))
            for binding in self.bindings:
                own = binding["package_id"] == package_id
                binding["entry_refs"] = [refs.get(ref, ref) for ref in binding["entry_refs"]]
                for skill in binding.get("skills", []):
                    skill["canonical_entry"] = refs.get(skill["canonical_entry"], skill["canonical_entry"])
                    if own and skill.get("provenance_snapshot") in moved:
                        skill["provenance_package_id"] = inactive["id"]
                if own and binding.get("template"):
                    binding.update(package_id=inactive["id"], enabled=False)
                elif own:
                    binding["entry_refs"] = [ref for ref in binding["entry_refs"] if not ref.startswith(inactive["id"] + "/")]

    def embedded(self, source, package, path, *, metadata=False):
        """Import instruction texts written inside a Python module and record what cannot be proven complete.

        ``metadata`` is for connector modules, whose declarations are kept as evidence too. Nothing is evaluated."""
        raw = self.read(source, path)
        try:
            text = raw.decode("utf-8")
            tree = ast.parse(text)
        except (UnicodeError, SyntaxError) as exc:
            raise ImportFailure("invalid_python", "Cannot parse instruction source", path=path) from exc
        nodes = list(ast.walk(tree))
        covered, records = self._declared_calls(source, path, tree)
        self.builtin_skill_composition(source, package, path, tree)
        email = path.endswith(_EMAIL_MODULE)
        email_declared = email and self.email_composition(source, path, tree)
        contracts = self.composition.get((source.id, path))

        def pending(message):
            source.issue(_PENDING, message, path=path, severity="pending")

        def record(node, status=_PENDING, **fields):
            records.append({**fields, "line": node.lineno, "status": status})

        def segment(node):
            return ast.get_source_segment(text, node)

        def extract(name, value, line):
            self.entry(source, package, path, "instruction", data=value.encode(), symbol=name, line=line,
                       destination=f"native/extracted/{path}/{name}.txt")

        def prose(node):
            return [part for part in ast.walk(node) if isinstance(part, ast.Constant) and isinstance(part.value, str)
                    and part.value and id(part) not in covered]

        for call in _calls(tree, "DomainError"):  # Validation messages are not instructions, and neither are docstrings.
            covered |= _ids(call)
        for node in nodes:
            if isinstance(node, (ast.Module, ast.ClassDef, *_FUNCTIONS)) and node.body and isinstance(node.body[0], ast.Expr):
                covered.add(id(node.body[0].value))
        for node in nodes:
            if not isinstance(node, (ast.Assign, ast.AnnAssign)) or node.value is None or id(node.value) in covered:
                continue
            targets = _targets(node)
            name, value = ast.unparse(targets[0]), _literal(node.value)
            instruction = any(word in name.upper() for word in ("INSTRUCTIONS", "GUIDANCE", "NOTE", "PROMPT"))
            if instruction and value and isinstance(value, str):
                if contracts:
                    record(node, symbol=name, reason="New embedded instruction has no Markdown declaration")
                else:
                    extract(name, value, node.lineno)
                    covered |= _ids(node.value)
            elif metadata:
                if isinstance(node, ast.Assign) and all(isinstance(target, ast.Name) for target in targets):
                    record(node, "native_metadata", symbol=name, expression=segment(node.value), literal=value)
            elif value is None and not contracts and (instruction or name in {"work", "bundle", "orientation"}):
                record(node, symbol=name, expression=segment(node.value))
        if metadata:
            for node in nodes:
                if not isinstance(node, _FUNCTIONS):
                    continue
                if node.name == "orientation":
                    if prose(node) or not any(isinstance(part, ast.Call) and id(part) in covered for part in ast.walk(node)):
                        record(node, symbol=node.name, expression=segment(node))
                        pending("Native orientation lacks complete declared composition")
                elif node.name == "guidance":
                    if contracts and prose(node):
                        pending("Native guidance contains undeclared prose")
                    returns = [part for part in ast.walk(node) if isinstance(part, ast.Return)]
                    value = _literal(returns[0].value) if len(returns) == 1 and returns[0].value else None
                    if isinstance(value, str):
                        extract(node.name, value, returns[0].lineno)
                        covered |= _ids(returns[0])
            for call in _calls(tree, "OperationDescriptor", "CatalogEntry", "NativeConnection", "CalendarProvider"):
                record(call, "native_metadata", expression=segment(call))
            if (any(item["status"] == _PENDING for item in records)
                    and not any(issue["code"] == _PENDING and issue.get("path") == path for issue in source.diagnostics)):
                pending("Undeclared native composition")
        else:
            for node in prose(tree):
                if len(node.value) >= 80 and node is not getattr(tree.body[0], "value", None):
                    record(node, text=node.value)
            if email and not email_declared:
                records = []
                for node in tree.body:
                    if isinstance(node, ast.FunctionDef) and node.name == "render":
                        record(node, symbol=node.name, expression=segment(node))
            if records:
                pending("Dynamic host instruction composition requires later integration")

        def evidence(name, value, status):
            self.put(source, package, path, kind="metadata", data=canonical(value), status=status,
                     destination=f"native/extracted/{path}/{name}.json")

        if contracts:
            evidence("composition", {"status": "declared_composition", "source_sha256": digest(raw), "contracts": contracts},
                     "declared_composition")
        if records:
            evidence("source-records", records, _PENDING if any(item["status"] == _PENDING for item in records) else "metadata")

    def links(self):
        for package in self.packages.values():
            files = package["files"]
            for path, item in files.items():
                if not path.endswith(".md") or "/provenance-snapshot/" in path:
                    continue
                for link in re.findall(r"\]\(([^\s)]+)(?:\s+[^)]*)?\)", decoded(item["content_base64"]).decode("utf-8", "replace")):
                    url = urlsplit(link.strip("<>"))
                    if url.scheme or url.netloc or not url.path:
                        continue
                    target = posixpath.normpath(posixpath.join(posixpath.dirname(path), unquote(url.path)))
                    if target not in files and not any(name.startswith(target.rstrip("/") + "/") for name in files):
                        self.diagnostics.append({"code": "missing_resource", "message": "Referenced local resource is not preserved",
                                                 **{key: item["provenance"][key] for key in ("source_id", "path")},
                                                 "target": target, "severity": "error"})

    def finish(self):
        self.isolate_templates()
        self.links()
        for package in self.packages.values():
            package["entries"].sort(key=lambda entry: entry["id"])
            package["files"] = dict(sorted(package["files"].items()))
        destinations = {asset["destination"] for asset in self.assets}
        for asset in self.assets:
            destination, package = asset["destination"], self.packages[asset["package_id"]]
            if asset["kind"] in {"skill", "template"}:
                folder = posixpath.dirname(destination) + "/"
                asset["resources"] = sorted(path for path in destinations if path.startswith(folder) and path != destination)
            refs = set()
            for entry, ref in zip(package["entries"], _refs(package)):
                if destination == f"{package['path']}/{entry['path']}" or (
                        entry["kind"] in {"skill", "template"}
                        and destination.startswith(f"{package['path']}/{posixpath.dirname(entry['path'])}/")):
                    refs.add(ref)
            asset["native_bindings"] = [
                {"kind": binding["kind"], "native_id": binding["native_id"]} for binding in self.bindings
                if refs.intersection(binding["entry_refs"]) or not refs and binding["package_id"] == package["id"]]
        records = [source.record() for _, source in sorted(self.sources.items())]
        errors, pending = (sum(issue["severity"] == severity for issue in self.diagnostics) for severity in ("error", "pending"))
        return {"schema_version": 2, "sources": records, "packages": list(self.packages.values()), "bindings": self.bindings,
                "assets": self.assets, "diagnostics": self.diagnostics,
                "coverage": {"complete": not errors and not pending, "errors": errors, "pending": pending,
                             "asset_count": len(self.assets), "package_count": len(self.packages)},
                "source_digest": digest(records)}


def _bundle_manifest(source, path, body):
    return {"content_base64": encoded(body), "sha256": digest(body), "source_id": source.id, "source_path": path}


def _read_bundle(inv, source, package, message, **details):
    path = package["path"] + "/agentic.yaml"
    body = inv.read(source, path)
    manifest = read_yaml(body)
    if manifest.get("id") != package["id"] or not isinstance(manifest.get("entries"), list):
        raise ImportFailure("invalid_manifest", message, **details)
    return manifest["entries"], _bundle_manifest(source, path, body)


def _import_role(inv, source, roles, role_id):
    path = f"roles/imported-roles/native/roles/{role_id}/role.yaml"
    manifest = read_yaml(inv.read(source, path))
    if identifier(manifest.get("id")) != role_id:
        raise ImportFailure("invalid_manifest", "Role ID does not match its path", path=path)
    inv.put(source, roles, path, kind="manifest", destination=f"native/roles/{role_id}/role.yaml")
    brief = relative(manifest.get("brief"))
    if not brief.startswith(posixpath.dirname(path) + "/"):
        raise ImportFailure("invalid_manifest", "Role brief is outside its bundle", path=brief)
    refs = [inv.entry(source, roles, brief, "instruction", destination=brief.removeprefix(roles["path"] + "/"))]
    skills = []
    for skill in manifest.get("skills", []):
        skill_id, skill_path = identifier(skill.get("id")), relative(skill.get("path"))
        package = inv.packages["overseer-role-skills" if skill_id == "learning-application" else "imported-role-skills"]
        root = package["path"] + "/"
        if not skill_path.startswith(root + "native/skills/") or not skill_path.endswith("/SKILL.md"):
            raise ImportFailure("invalid_manifest", "Role skill is outside its canonical package", path=skill_path)
        added = {item: (inv.entry if item == skill_path else inv.put)(source, package, item, destination=item.removeprefix(root))
                 for item in inv.source_paths(source, posixpath.dirname(skill_path))}
        refs.append(added[skill_path])
        skills.append({"native_skill_id": skill_id, "canonical_entry": refs[-1]})
    inv.binding(source, role_id, roles, refs, kind="role", manifest_path=path, skills=skills)


def _check_bundle(inv, source, package):
    path = package["path"] + "/agentic.yaml"
    entries, manifest = _read_bundle(inv, source, package, "Invalid bundled package manifest", path=path)
    if not same_entries(entries, package):
        raise ImportFailure("invalid_manifest", "Bundle entries disagree with native bindings", path=path)
    package["manifest_file"] = manifest


def _import_library(inv, source, package_id):
    package = inv.package(package_id, source.owner, True)
    root = package["path"] + "/"
    entries, manifest = _read_bundle(inv, source, package, "Invalid runtime instruction manifest")
    refs = []
    for entry in entries:
        path = relative(entry["path"])
        if entry.get("kind") != "instruction" or not (
                path.startswith("messages/") or package_id == "tool-instructions" and path == "messages.json"):
            raise ImportFailure("invalid_manifest", "Invalid runtime instruction entry")
        refs.append(inv.entry(source, package, root + path, "instruction", destination=path, entry_id=entry["id"]))
    for path in ("index.json", "README.md"):
        inv.put(source, package, root + path, destination=path)
    package["manifest_file"] = manifest
    inv.binding(source, package_id, package, refs, kind="builtin")


def _compose_roles(inv, source):
    packages = [inv.package(name, source.owner, True) for name in ("imported-roles", "imported-role-skills", "overseer-role-skills")]
    for role in ROLE_IDS:
        if role not in LATER_ROLE_IDS or inv.exists(source, f"roles/imported-roles/native/roles/{role}/role.yaml"):
            inv.attempt(source, _import_role, inv, source, packages[0], role)
    for package in packages:
        inv.attempt(source, _check_bundle, inv, source, package)
    if inv.relocated_instructions:
        for package_id in ("runtime-instructions", "tool-instructions"):
            inv.attempt(source, _import_library, inv, source, package_id)


def _compose_host(inv, source, selected):
    package = inv.package("imported-host-builtins", source.owner, True)
    root = f"app/{inv.host_package}/"
    inv.attempt(source, inv.tree, source, package, root + "agents/skills")
    inv.attempt(source, inv.tree, source, package, root + "bootstrap/instructions", advertise=False, template=True)
    for path in sorted(package["files"]):
        if "/bootstrap/instructions/" in path and path.endswith(".md"):
            inv.entry(source, package, path.removeprefix("native/"), "instruction", template=True)
    modules = [root + path for path in HOST_PYTHON]
    inv.attempt(source, inv.declared, source, package, root + "agentic/assets/index.json", modules)
    for path in modules:
        inv.attempt(source, inv.embedded, source, package, path)
    inv.binding(source, "host", package, _refs(package), kind="builtin")
    terminal = "agent-terminal-control"  # Retired; only sources of older recorded inventories still ship it.
    if inv.exists(source, f"app/plugins/{terminal}/plugin.yaml"):
        inv.attempt(source, inv.native_manifest, source, inv.package("imported-terminal-control", terminal, terminal in selected),
                    f"app/plugins/{terminal}/plugin.yaml", base="app")
    _compose_template(inv, source, package, "app/templates/plugins/basic")


def _compose_template(inv, source, package, root):
    inv.attempt(source, inv.native_manifest, source, package, root + "/plugin.yaml", base=root, template=True)
    inv.attempt(source, inv.tree, source, package, root, template=True)


def _compose_email(inv, source, guidance_root):
    package = inv.package("imported-email-management", source.owner, source.enabled)
    inv.attempt(source, inv.native_manifest, source, package, "plugin.yaml")
    inv.attempt(source, inv.email_guide, source, package, guidance_root)
    # The factory template inside the plugin, its nested SKILL.md included, is inactive provenance.
    for entry in package["entries"]:
        if "/instance-template/" in entry["path"]:
            entry["kind"] = "template"
            entry["native"].update(template=True, enabled=False)
    for asset in inv.assets:
        if asset["package_id"] == package["id"] and "/instance-template/" in asset["destination"]:
            asset.update(template=True, enabled=False)


def _compose_content(inv, source):
    package = inv.package("imported-content", source.owner, source.enabled)
    for skill in CONTENT_SKILLS:
        inv.attempt(source, inv.tree, source, package, "skills/" + skill)
    inv.attempt(source, inv.tree, source, package, "experiences/case-studies", advertise=False)
    inv.attempt(source, inv.put, source, package, "PROVENANCE.md", kind="provenance")
    inv.binding(source, "content", package, _refs(package), kind="extension")
    _compose_template(inv, source, package, "templates/creative-channel")
    if "content-library" not in inv.sources:
        source.issue("missing_source", "Content requires the supplied content-library metadata source")


def _compose_metadata(inv, source, modules):
    package = inv.package(f"imported-{source.id}-metadata", source.owner, source.enabled)
    paths = [f"qorqut_{source.id}/{module}.py" for module in modules]
    inv.attempt(source, inv.declared, source, package, INDEX_PATHS[source.id], paths)
    for path in paths:
        inv.attempt(source, inv.embedded, source, package, path, metadata=True)
    for tree in ("docs", "skills"):
        if inv.exists(source, tree):
            inv.attempt(source, inv.tree, source, package, tree, advertise=tree == "skills")
    empty = not package["entries"]
    inv.binding(source, source.id, package, _refs(package), kind="extension", metadata_only=empty)
    source.issue("metadata_only" if empty else "metadata_and_guidance",
                 "No standalone skill is supplied; provider code is excluded", severity="info")


def _compose_connector(inv, source, index_paths):
    package = inv.package(f"imported-{source.id}", source.owner, source.enabled)
    index = next((path for path in index_paths if inv.exists(source, path)), index_paths[0])
    inv.attempt(source, inv.declared, source, package, index, {f"qorqut_{source.id}/extension.py"})
    if not package["entries"]:
        source.issue("missing_resource", "Selected connector has no declared guidance", path=index)
    inv.binding(source, source.id, package, _refs(package), kind="extension")


def _compose_custom(inv, descriptor):
    if (not isinstance(descriptor, dict) or set(descriptor) != {"id", "root", "owner", "kind", "enabled"}
            or descriptor["kind"] not in {"plugin", "skill"} or not isinstance(descriptor["enabled"], bool)
            or not isinstance(descriptor["owner"], str) or not descriptor["owner"]):
        raise ImportFailure("invalid_sources", "Custom descriptor requires id/root/owner/kind/enabled")
    source_id = "custom-" + identifier(descriptor["id"])
    if source_id in inv.sources:
        raise ImportFailure("duplicate_native_id", "Duplicate custom source ID", source_id=source_id)
    source = Source(source_id, descriptor["root"], descriptor["owner"], descriptor["enabled"], inv.diagnostics)
    inv.sources[source_id] = source
    package = inv.package("imported-" + source_id, source.owner, source.enabled)
    if descriptor["kind"] == "plugin":
        inv.attempt(source, inv.native_manifest, source, package, "plugin.yaml")
    elif inv.exists(source, "SKILL.md"):
        ref = inv.entry(source, package, "SKILL.md")
        inv.attempt(source, inv.tree, source, package, "", advertise=False)
        inv.binding(source, descriptor["id"], package, [ref], kind="skill")
    else:
        source.issue("missing_resource", "Custom skill root has no SKILL.md", path="SKILL.md")


def _missing(inv, source_id, message):
    inv.diagnostics.append({"code": "missing_source", "message": message, "source_id": source_id, "path": None, "severity": "error"})


def _compose_inventory(inv, selected, custom_sources, email_guidance_root):
    """Compose the inventory from ``inv.sources``. The order of the steps is the order of the recorded lists.

    The content, content-library, paper and terminal steps serve recorded inventories only and must stay for them."""
    sources = inv.sources
    if "roles" in sources:
        _compose_roles(inv, sources["roles"])
    if "host" in sources:
        _compose_host(inv, sources["host"], selected)
    if "email" in sources:
        _compose_email(inv, sources["email"], email_guidance_root)
    if "content" in sources:
        _compose_content(inv, sources["content"])
    if "content-library" in sources:
        source, package = sources["content-library"], inv.packages.get("imported-content")
        if package is None:
            source.issue("missing_source", "Content library requires canonical qorqut-content assets")
        else:
            inv.attempt(source, inv.native_manifest, source, package, "plugin.yaml", canonical=package)
    if "content" in selected and "content" not in sources:
        _missing(inv, "content", "Selected content source was not supplied")
    # Telegram exports made before its contract folder keep the index below resources/.
    for source_id, compose, argument, label in (
            ("paper", _compose_metadata, ("native", "extension", "outreach"), "extension"),
            ("fastmail", _compose_metadata, ("operations", "extension"), "extension"),
            ("telegram", _compose_connector, (INDEX_PATHS["telegram"], "qorqut_telegram/resources/index.json"), "connector guidance"),
            ("whatsapp", _compose_connector, (INDEX_PATHS["whatsapp"],), "connector guidance")):
        if source_id in sources:
            compose(inv, sources[source_id], argument)
        elif source_id in selected:
            _missing(inv, source_id, f"Selected {label} source was not supplied")
    if not isinstance(custom_sources, (list, tuple)):
        raise ImportFailure("invalid_sources", "custom_sources must be explicit descriptors")
    for descriptor in custom_sources:
        _compose_custom(inv, descriptor)
    asset_roots = {
        "host": (f"app/{inv.host_package}/agents/skills", "app/plugins", "app/templates/plugins"),
        "roles": ("roles/imported-roles/native/roles", "operations/imported-role-skills/native/skills",
                  "overseer/overseer-role-skills/native/skills"),
        "content": ("skills", "templates"), "email": ("skills",), "content-library": ("skills",)}
    for source_id, source in sources.items():
        custom = ("skills", "critic", "templates") if source_id.startswith("custom-") else ()
        for root in asset_roots.get(source_id, custom):
            for path in (inv.attempt(source, inv.source_paths, source, root) or ()) if inv.exists(source, root) else ():
                if posixpath.basename(path) in {"SKILL.md", "role.yaml", "plugin.yaml"} and path not in source.classified:
                    source.issue("unclassified_asset", "Candidate asset has not been classified", path=path)
    return deepcopy(inv.finish())


def _export_components(export_root, components, source_roots, installed):
    """The export component of each supplied source, whose root must be where the export keeps that source."""
    from .installation import SOURCES, connector_root

    by_name, result = {component["name"]: component for component in components}, {}
    for key, path in source_roots.items():
        if key in installed:
            if absolute(path) != absolute(installed[key]["root"]):
                raise ValueError("Installed source root does not match its distribution: " + key)
            continue
        name = SOURCES.get(key, "qorqut-code")
        if key == "fastmail" and name not in by_name:
            name = "qorqut-code"  # Fastmail is a contract folder of the code in later exports.
        component = by_name.get(name)
        if component is not None:
            expected = export_root / component["destination"]
            if key == "roles":
                expected /= "src/qorqut_agentic/resources/defaults"
            elif key != "host" and name == "qorqut-code":
                expected = connector_root(expected, key)
        if component is None or absolute(path) != expected:
            raise ValueError("Source root does not match its export component: " + key)
        result[key] = component
    return result


def inventory_sources(source_roots, selected_extensions, custom_sources=(), *, email_guidance_root=None, export_root=None, installed_sources=()):
    """``source_roots`` maps SOURCE_IDS to folders; a custom source is ``{id, root, owner, kind: plugin|skill, enabled}``."""
    from . import installed_sources as wheels

    if not isinstance(source_roots, dict) or set(source_roots) - SOURCE_IDS:
        raise ImportFailure("invalid_sources", "Unknown source IDs", allowed=sorted(SOURCE_IDS))
    if not isinstance(selected_extensions, (list, tuple, set)) or any(not isinstance(item, str) for item in selected_extensions):
        raise ImportFailure("invalid_selection", "selected_extensions must be an explicit collection of IDs")
    selected = set(selected_extensions)
    if set(installed_sources) - (wheels.CONNECTORS & selected & source_roots.keys()):
        raise ImportFailure("invalid_selection", "Installed instruction sources must be explicitly selected connectors")
    installed = {key: wheels.installed_source(key) for key in installed_sources}
    if selected - wheels.CONNECTORS - {"content", "paper", "email-management", "agent-terminal-control"}:
        raise ImportFailure("invalid_selection", "Unknown selected extension", ids=sorted(selected))
    components, verified = {}, (None, None)
    if export_root is not None:
        try:
            export_root = absolute(export_root)
            verified = source_snapshot.validate_export(export_root)
            components = _export_components(export_root, verified[0]["components"], source_roots, installed)
        except (OSError, ValueError) as exc:
            raise ImportFailure("invalid_export", str(exc)) from exc
    inv = Inventory()
    for required in ("host", "roles", "email"):
        if required not in source_roots:
            _missing(inv, required, "Required source was not supplied")
    for source_id, root in source_roots.items():
        owner = {"email": "email-management", "content-library": "content"}.get(source_id, source_id)
        try:
            inv.sources[source_id] = Source(
                source_id, root, owner, source_id in {"host", "roles"} or owner in selected, inv.diagnostics,
                export_component=components.get(source_id), manifest_digest=verified[1],
                installed_distribution=installed.get(source_id))
        except ImportFailure as exc:
            inv.diagnostics.append({"code": exc.code, "message": exc.message, "source_id": source_id, "severity": "error", **exc.details})
    result = _compose_inventory(inv, selected, custom_sources, email_guidance_root)
    if any(wheels.installed_source(key) != value for key, value in installed.items()):
        raise ImportFailure("installed_source_changed", "Installed wheel RECORD changed during capture")
    if export_root is not None:
        try:
            if source_snapshot.validate_export(export_root) != verified:
                raise ValueError("Export manifest changed during capture")
        except (OSError, ValueError) as exc:
            raise ImportFailure("invalid_export", str(exc)) from exc
    return result
