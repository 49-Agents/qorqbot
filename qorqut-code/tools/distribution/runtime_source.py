#!/usr/bin/env python3
"""Project a verified source export into the native runtime subset, then audit that subset and its wheels.

    runtime_source.py project --source EXPORT --output NEW_DIRECTORY --report NEW_BUILD_REPORT.json
    runtime_source.py audit   --source RUNTIME_SOURCE [--wheels WHEELS_DIRECTORY] [--report NEW_AUDIT_REPORT.json]
    runtime_source.py audit   --prepared PREPARED_DIRECTORY [--report NEW_AUDIT_REPORT.json]

Builder-only. Nothing here runs in a delivered installation, creates an instance, reads a credential, contacts a provider
or installs anything. The input export (``tools/export-source.py``) is never edited: its commits and trees identify the
origin, the recomputed snapshot digests in the new ``SOURCE-MANIFEST.json`` identify the runtime subset. The full
exclusion/edit/provenance report goes only to the separately requested ``--report`` file, never into the delivered source.

``project`` exits 0 when a new runtime source was written, 2 for any refusal. ``audit`` exits 0 only with no finding, 1 when
the payload still carries findings (the JSON says which are known extraction blockers and which are policy leaks), 2 for an
unreadable or tampered input. A clean audit is a statement about this content policy only, never a qualification.
"""
import argparse
import ast
from collections import Counter
import configparser
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import sys
import tomllib
import zipfile

POLICY = "qorqbot-native-runtime-v1"
CORE_COMPONENTS = ("qorqut-code", "qorqut-operations", "qorqut-context", "dashboard", "qorqut-agentic",
                   "qorqut-system", "document-history", "email-management", "email-engine")
# Never shipped; matched by name token, so a renamed checkout of one is still recognised.
EXCLUDED_FAMILIES = (
    ("paper", re.compile(r"(?:^|-)paper(?:-|$)")),
    ("content", re.compile(r"(?:^|-)content(?:-(?:library|thinking))?(?:-|$)|^content-library$")),
    ("cloudflare", re.compile(r"cloudflare")))
EXCLUDED_IMPORT_ROOTS = frozenset({"qorqut_paper", "email_outreach", "qorqut_content", "content_library"})

_TEST_DIRS = {"tests", "test", "__tests__", "__snapshots__", "test-results", "coverage"}
_DEV_DIRS = {".git", ".github", ".gitlab", ".circleci", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".tox", ".nox",
             "__pycache__"}
_DEV_FILES = {".pre-commit-config.yaml", "pytest.ini", "tox.ini", ".coverage", "Makefile", "conftest.py"}
_GIT_FILES = {".gitignore", ".gitattributes", ".gitmodules"}
# Data trees whose git files are content, not repository control.
_RUNTIME_DATA = {"qorqut-code": ("app/templates/", "app/plugins/"),
                 "qorqut-agentic": ("src/qorqut_agentic/resources/",)}
_PRIVATE_ROOTS = {"execution", "inventory", "worktrees"}
_REPORTS = {"REPORT.md", "RESULT.md", "IMPLEMENTATION-PLAN.md"}
_PROVENANCE = {"source-control-metadata", "private-artifact", "source-only-report"}
_RELEASE_HELPERS = {"__init__.py", "lifetime.py", "reference_targets.py", "continuity.py"}
_RELEASE_SCRIPTS = ("release-worker", "qorqut-release-worker")
_RELEASE_TARGET = "qorqut.release_worker.cli:main"
HOST_EXCLUDES = (
    "tools", *("docs/" + name for name in ("release", "distribution", "v1.2", "INSTALLED-TOOLING.md")),
    "app/scripts", *("app/tools/" + name for name in (
        "release_worker", "check_installed_host.py", "installed_host_probe.py", "rehearse_agentic_install.py",
        "prepare_agentic_helper_manifest.py", "browser/build_runtime.py")),
    # The WhatsApp helper ships compiled in its extension folder; its source is published separately.
    "extensions/whatsapp/native", "extensions/whatsapp/tools")


def _under(folder, *names):
    return tuple(f"{folder}/{name}" for name in names)


def _extension(name, *more, guide="plugin/skills/{}/SKILL.md"):
    return _under(f"qorqut-code/extensions/{name}", "extension.yaml", f"code/qorqut_{name}/extension.py",
                  *([guide.format(name)] if guide else []), "LICENSE", *more)


_DEFAULTS = "qorqut-agentic/src/qorqut_agentic/resources/defaults"
# Paths from the export root; the audit reports a missing one.
REQUIRED_RUNTIME_ASSETS = {
    "initialization": ("qorqut-code/app/qorqut/bootstrap/initialize.py",),
    "migrations": _under("qorqut-code/app/qorqut", "migration/upgrade.py", "agentic/upgrade.py"),
    "recovery": _under("qorqut-code", "app/qorqut/bootstrap/recovery.py", "app/qorqut/storage/recovery.py",
                       "app/qorqut/storage/full_recovery.py", "qorqut-context/qorqut_context/recovery.py"),
    "templates-and-schemas": (
        _DEFAULTS + "/operations/source-instructions/host/app/templates/plugins/basic/plugin.yaml",
        "qorqut-code/app/package-sources.json", "qorqut-code/app/requirements.txt"),
    "native-helpers": _under("qorqut-code", "app/qorqut/bootstrap/browser_init.cjs",
                             "app/tools/browser/desktop_session.py", "app/tools/browser/run-agent-browser",
                             "app/tools/browser/package.json", "dashboard/index.html", "dashboard/pty_broker.py"),
    "legacy-terminals": _under(
        "qorqut-code/dashboard", "js/terminal.js", "js/xterm.js", "css/xterm.css", "js/agent-start.js",
        "js/agent-mode.js", "css/agent-mode.css", "js/agent-trust-row.js", "js/agent-terminal-view.js",
        "css/legacy-terminals.css", "LICENSES/xterm-MIT.txt", "THIRD-PARTY-NOTICES.md"),
    "on-call-licences": _under(
        "qorqut-code/dashboard", "LICENSES/vad-web-ISC.txt", "LICENSES/onnxruntime-web-MIT.txt",
        "LICENSES/onnxruntime-web-ThirdPartyNotices.txt", "THIRD-PARTY-NOTICES.md"),
    "core-instructions": (_DEFAULTS + "/roles/imported-roles",
                          _DEFAULTS + "/operations/source-instructions/email/plugin.yaml",
                          "qorqut-code/app/qorqut/release_worker/lifetime.py"),
    "email-engine": _under("services/email-engine", "pyproject.toml", "LICENSE", "engine_email/__main__.py"),
    # A built-in extension ships as its whole folder; no wheel is built from its pyproject.
    **{name: _extension(name) for name in ("treg", "google", "openrouter", "slack")},
    "mail": _extension("mail", guide=None),
    "fastmail": _extension("fastmail"),
    "whatsapp": _extension("whatsapp", "LICENSES/GPL-3.0.txt", "SOURCE-AVAILABILITY.md"),
    "imessage": _extension("imessage"),
    "telegram": _extension("telegram", guide="plugin/instructions/setup.md")}
# Files a first-party wheel gets from its build, not from the source; a name ending in / is a folder.
BUILT_PACKAGE_DATA = {"qorqut-whatsapp": {
    ("qorqut_whatsapp", pattern): "qorqut_whatsapp/" + member for pattern, member in (
        ("bin/whatsapp-personal", "bin/whatsapp-personal"), ("build.json", "build.json"),
        ("third_party/**/*", "third_party/"))}}
_NOTICE = re.compile(r"^(?:LICENSE|LICENCE|NOTICE|COPYING|THIRD[-_ ]PARTY)(?:[-_.].*)?$", re.I)
# Optional payloads, recognised by whole name tokens in a path.
PAYLOAD_GROUPS = {
    "cloudflare": (("cloudflare",),),
    "paper": (("paper",),),
    "content": (("qorqut", "content"), ("content", "library"))}
# The email engine is core, its fastmail.py included; engine_email/ is the same package inside a wheel.
_CORE_ENGINE = ("services/email-engine/", "engine_email/")
_CODE_SUFFIXES = {".py", ".go", ".js", ".mjs", ".cjs", ".css", ".html", ".svg"}


def load_snapshot(path=None):
    """The app's source_snapshot module, run from this checkout without writing bytecode."""
    path = Path(path) if path else Path(__file__).resolve().parents[2] / "app/qorqut/source_snapshot.py"
    module = type(sys)("qorqut_source_snapshot")
    exec(compile(path.read_bytes(), str(path), "exec"), module.__dict__)
    return module


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def _file_digest(path):
    return _digest(Path(path).read_bytes())


def _pretty(value):
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode()


def _family(name):
    return next((family for family, pattern in EXCLUDED_FAMILIES if pattern.search(name)), None)


def select_components(components, allow=CORE_COMPONENTS, require_all=True):
    """(kept, [(removed, family)]); a component that is in neither list is refused."""
    keep = [c for c in components if c["name"] in allow]
    drop = [(c, _family(c["name"])) for c in components if c["name"] not in allow]
    unknown = ", ".join(f"{c['name']!r} ({c['destination']}, {c['commit'][:12]})" for c, family in drop if not family)
    if unknown:
        raise ValueError(
            f"Review required: component {unknown} is neither in the native-core allowlist nor in the explicitly "
            "excluded optional-component families. It is not shipped or silently dropped: a reviewed payload decision "
            "must add it to one list first.")
    names = {c["name"] for c in components}
    missing = [name for name in allow if name not in names]
    if require_all and missing:
        raise ValueError("The export lacks native-core component(s): " + ", ".join(missing))
    for component, _ in drop:
        for other in keep:
            if other["destination"].startswith(component["destination"] + "/"):
                raise ValueError(f"Kept component {other['name']!r} is nested inside excluded component "
                                 f"{component['name']!r}; review the layout before projecting")
    return keep, drop


def _deepest_first(components):
    return sorted(components, key=lambda c: len(c["destination"]), reverse=True)


def _owner(components, relative):
    return next((c for c in components if relative.startswith(c["destination"] + "/")), None)


def _files(source):
    """(path, relative) of every file and symlink but the manifest, folder by folder in sorted order."""
    for directory, names, files in os.walk(source):
        names.sort()
        folder = Path(directory)
        for name in sorted(files + [n for n in names if (folder / n).is_symlink()]):
            path = folder / name
            relative = path.relative_to(source).as_posix()
            if relative != "SOURCE-MANIFEST.json":
                yield path, relative


def development_metadata(parts):
    """Caches, tool folders and compiled Python files; extension bundles leave these out too."""
    name = parts[-1]
    return not _DEV_DIRS.isdisjoint(parts) or name in _DEV_FILES or name.endswith((".pyc", ".pyo"))


def _test_case(name):
    return bool(re.search(r"\.(?:test|spec)\.(?:[cm]?js|tsx?|jsx)$", name)) or name.endswith("_test.go")


def exclusion(component, local):
    """The first reason to leave a component-relative path out of the runtime, or None."""
    parts = PurePosixPath(local).parts
    top, name = parts[0], parts[-1]
    if not _TEST_DIRS.isdisjoint(parts):
        return "test-suite"
    if top in _PRIVATE_ROOTS:
        return "private-artifact"
    if len(parts) == 1 and name in _REPORTS:
        return "source-only-report"
    if name in _GIT_FILES and not local.startswith(_RUNTIME_DATA.get(component, ())):
        return "source-control-metadata"
    if development_metadata(parts):
        return "development-metadata"
    if _test_case(name):
        return "test-case"
    if top in {"deploy", "scripts", "evaluations", "examples"}:
        return "development-deployment-tools"
    if component == "qorqut-code":
        if any(local == excluded or local.startswith(excluded + "/") for excluded in HOST_EXCLUDES):
            return "build-deployment-tools"
        release = "app/qorqut/release_worker/"
        if local.startswith(release) and local.removeprefix(release) not in _RELEASE_HELPERS:
            return "release-executor"
    if component in {"dashboard", "qorqut-operations", "email-engine"} and top == "tools":
        return "build-tools"
    return None


def _runtime_pyproject(raw):
    """The host's pyproject.toml without the developer release entry points, and nothing else changed."""
    text = raw.decode()
    expected = tomllib.loads(text)
    scripts = expected.get("project", {}).get("scripts", {})
    for name in _RELEASE_SCRIPTS:
        if scripts.get(name) != _RELEASE_TARGET:
            raise ValueError("Unexpected release entry point; review the runtime policy: " + name)
        text, count = re.subn(rf'(?m)^{re.escape(name)}\s*=\s*"{re.escape(_RELEASE_TARGET)}"\s*\n', "", text)
        if count != 1:
            raise ValueError("Cannot remove release entry point: " + name)
        del scripts[name]
    text = re.sub(r'(?m)^"qorqut\.release_worker"\s*=\s*\["installation\.schema\.json"\]\s*\n', "", text)
    expected.get("tool", {}).get("setuptools", {}).get("package-data", {}).pop("qorqut.release_worker", None)
    if tomllib.loads(text) != expected:
        raise ValueError("Runtime metadata edit changed unrelated fields")
    return text.encode()


def _runtime_release_init(raw):
    if b"from .worker import" not in raw:
        raise ValueError("Unexpected release_worker package initializer; review the runtime policy")
    return b'"""Shared runtime/session helpers; release execution is not included in the download."""\n'


_EDITS = {
    ("qorqut-code", "app/pyproject.toml"): ("release-entry-points", _runtime_pyproject),
    ("qorqut-code", "app/qorqut/release_worker/__init__.py"): ("release-worker-initializer", _runtime_release_init)}


def _unlinked(path, what):
    """The absolute path, refused when an existing part of it is a symbolic link."""
    path = Path(os.path.abspath(path))
    for probe in [*reversed(path.parents), path][1:]:
        try:
            info = os.lstat(probe)
        except FileNotFoundError:
            break
        if stat.S_ISLNK(info.st_mode):
            raise ValueError(f"{what} must not pass through a symbolic link: {probe}")
    return path


def _overlaps(a, b):
    return a.is_relative_to(b) or b.is_relative_to(a)


def _check_locations(source, output, report):
    source, output = _unlinked(source, "Source"), _unlinked(output, "Runtime output")
    if os.path.lexists(output):
        raise ValueError("Runtime output must be new")
    if _overlaps(source, output):
        raise ValueError("Runtime output must not overlap the source")
    if not output.parent.is_dir():
        raise ValueError("The parent of the runtime output must be an existing directory")
    if report is not None:
        report = _unlinked(report, "Build report")
        if os.path.lexists(report):
            raise ValueError("Build report must be a new file")
        if _overlaps(report, source) or _overlaps(report, output):
            raise ValueError("The build report must not be written inside the source or the delivered runtime")
        if not report.parent.is_dir():
            raise ValueError("The parent of the build report must be an existing directory")
    return source, output


def _index(snapshot, root, components):
    return {c["destination"] + "/" + record["path"]: record
            for c in components for record in snapshot.component_records(root, c, components)}


def _check_links(root):
    real = root.resolve(strict=True)
    for path in sorted(root.rglob("*")):
        if not path.is_symlink():
            continue
        try:
            inside = path.resolve(strict=True).is_relative_to(real)
        except (OSError, RuntimeError):
            inside = False
        if not inside:
            raise ValueError("Runtime selection leaves an unavailable symlink target: "
                             + path.relative_to(root).as_posix())


def project(source, output, snapshot=None, *, allow=CORE_COMPONENTS, require_all=True, report_path=None):
    """Write the runtime subset of source to the new folder output, whole or not at all; returns its provenance."""
    snapshot = snapshot or load_snapshot()
    source, output = _check_locations(source, output, report_path)
    original, original_sha = snapshot.validate_export(source)
    components = original["components"]
    keep, drop = select_components(components, allow, require_all)
    kept_names = {c["name"] for c in keep}
    deepest = _deepest_first(components)
    plan = []  # (entry as the record lists it, path inside its component)
    for path, relative in _files(source):
        component = _owner(deepest, relative)
        if component is None:
            raise ValueError("Unowned source file: " + relative)
        name, local = component["name"], relative[len(component["destination"]) + 1:]
        reason = exclusion(name, local) if name in kept_names else "component-excluded"
        plan.append(({"path": relative, "component": name, "reason": reason, "bytes": path.lstat().st_size}, local))
    before = _index(snapshot, source, components)
    if {entry["path"] for entry, _ in plan} != set(before):
        raise ValueError("Export file list differs from its validated snapshot; re-export")
    staging = output.parent / f".{output.name}.runtime-staging-{os.getpid()}"
    if os.path.lexists(staging):
        raise ValueError("A stale runtime staging directory exists: " + staging.name)
    removed = [entry for entry, _ in plan if entry["reason"]]
    retained = [entry for entry, _ in plan if not entry["reason"]]
    changed = []
    try:
        staging.mkdir()
        for component in keep:
            (staging / component["destination"]).mkdir(parents=True, exist_ok=True)
        for entry, local in plan:
            if entry["reason"]:
                continue
            origin, target = source / entry["path"], staging / entry["path"]
            target.parent.mkdir(parents=True, exist_ok=True)
            if origin.is_symlink():
                target.symlink_to(os.readlink(origin))
            elif edit := _EDITS.get((entry["component"], local)):
                label, rewrite = edit
                data = rewrite(origin.read_bytes())
                with target.open("xb") as handle:
                    handle.write(data)
                shutil.copystat(origin, target)
                changed.append({"path": entry["path"], "edit": label, "source_sha256": _file_digest(origin),
                                "runtime_sha256": _file_digest(target)})
            else:
                shutil.copy2(origin, target)
        _check_links(staging)
        manifest = json.loads(json.dumps(original))
        manifest["components"] = [c for c in manifest["components"] if c["name"] in kept_names]
        for component in manifest["components"]:
            component["snapshot_sha256"] = snapshot.component_digest(staging, component, manifest["components"])
        (staging / "SOURCE-MANIFEST.json").write_bytes(snapshot.canonical(manifest) + b"\n")
        runtime_sha = snapshot.validate_export(staging)[1]
        # Retained files equal the input but for the recorded edits, and nothing else disappeared.
        after = _index(snapshot, staging, manifest["components"])
        edits = {change["path"]: change for change in changed}
        for path, found in after.items():
            if path not in edits:
                if found != before.get(path):
                    raise ValueError("Retained file differs from the input: " + path)
            elif (found.get("sha256") != edits[path]["runtime_sha256"]
                    or found["executable"] != before[path]["executable"]):
                raise ValueError("Recorded edit does not match the projected file: " + path)
        if set(before) - set(after) != {entry["path"] for entry in removed}:
            raise ValueError("Removed paths do not match the recorded exclusions")
        if snapshot.validate_export(source)[1] != original_sha or _index(snapshot, source, components) != before:
            raise ValueError("Source changed during runtime projection")
        os.rename(staging, output)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    if snapshot.validate_export(output)[1] != runtime_sha:
        raise ValueError("Runtime source changed after projection")

    by_reason, by_component = {}, {}
    for entry in removed:
        for table, key in ((by_reason, entry["reason"]), (by_component, entry["component"])):
            row = table.setdefault(key, {"files": 0, "bytes": 0})
            row["files"] += 1
            row["bytes"] += entry["bytes"]
    return {
        "format": 1, "policy": POLICY, "origin_manifest_sha256": original_sha, "origin_manifest": original,
        "manifest_sha256": runtime_sha, "manifest": manifest, "components": manifest["components"],
        "components_removed": [{**{key: c[key] for key in ("name", "destination", "commit", "tree")}, "family": family}
                               for c, family in drop],
        "retained_files": len(retained), "retained_bytes": sum(entry["bytes"] for entry in retained),
        "excluded": removed, "excluded_files": len(removed), "excluded_bytes": sum(e["bytes"] for e in removed),
        "excluded_by_reason": by_reason, "excluded_by_component": by_component, "modified": changed,
        "tooling": {"runtime_source_sha256": _file_digest(Path(__file__).resolve())},
        "note": "Commit/tree identify the original export. Snapshot hashes identify the runtime subset, "
                "not the full Git tree."}


def _write_private(path, data):
    """Create a new owner-only file, never through a link; returns the data's digest."""
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    with os.fdopen(descriptor, "wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    return _digest(data)


def _group_of(text):
    words = [word for word in re.split(r"[^a-z]+", text.lower()) if word]
    return next((group for group, sequences in PAYLOAD_GROUPS.items()
                 if any(tuple(words[i:i + len(s)]) == s for s in sequences for i in range(len(words)))), None)


def payload_group(relative, packaged=False):
    """The optional-payload group of a path, or None; only code, packaged resources and dashboard assets count.

    packaged says the path lies inside a Python package or wheel.
    """
    path = PurePosixPath(relative)
    parts = path.parts
    if relative.startswith(_CORE_ENGINE):
        return None
    # Agentic's connector prose is data: it loads no provider and grants no tool.
    if ("qorqut_agentic/resources/defaults/operations/source-instructions/" in relative
            and path.suffix in {".md", ".json", ".yaml"}):
        return None
    if any(part in {"docs", "doc"} or re.match(r"^(?:migrations?|migrate|migration_.*)$", part) for part in parts):
        return None
    for directory in parts[:-1]:
        if group := _group_of(directory):
            return group
    group = _group_of(PurePosixPath(parts[-1]).stem)
    counts = (path.suffix in _CODE_SUFFIXES or path.name in {"go.mod", "go.sum"} or packaged
              or "providers" in parts[:-1] or "dashboard" in parts and not {"js", "css", "icons"}.isdisjoint(parts))
    return group if counts else None


def _catches_import_error(handler):
    if handler.type is None:
        return True
    caught = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
    return any(isinstance(node, ast.Name)
               and node.id in {"ImportError", "ModuleNotFoundError", "Exception", "BaseException"} for node in caught)


def _imports(node, guarded=False):
    """(level, module, names, line, guarded by except ImportError) of each import outside TYPE_CHECKING."""
    if isinstance(node, ast.Import):
        for alias in node.names:
            yield 0, alias.name, (), node.lineno, guarded
    elif isinstance(node, ast.ImportFrom):
        yield node.level, node.module or "", tuple(alias.name for alias in node.names), node.lineno, guarded
    elif isinstance(node, (ast.Try, ast.TryStar)):
        inside = guarded or any(map(_catches_import_error, node.handlers))
        for child in node.body:
            yield from _imports(child, inside)
        for child in [*node.handlers, *node.orelse, *node.finalbody]:
            yield from _imports(child, guarded)
    else:
        test = node.test if isinstance(node, ast.If) else None
        typing = "TYPE_CHECKING" in (getattr(test, "id", None), getattr(test, "attr", None))
        for child in node.orelse if typing else ast.iter_child_nodes(node):
            yield from _imports(child, guarded)


def _bound_names(body):
    """Names bound at module level; "*" when the module re-exports or resolves names dynamically."""
    for node in body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            yield node.name
            if node.name == "__getattr__":
                yield "*"
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                yield "*" if alias.name == "*" else alias.asname or alias.name.split(".")[0]
        elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
                yield from (name.id for name in ast.walk(target) if isinstance(name, ast.Name))
        elif isinstance(node, (ast.If, ast.Try, ast.With, ast.For, ast.While)):
            for block in (node, *getattr(node, "handlers", ())):
                for field in ("body", "orelse", "finalbody"):
                    yield from _bound_names(getattr(block, field, ()))


def _module_index(files):
    """({dotted name: path} of the modules that sit directly in a package, the package folders)."""
    paths = [PurePosixPath(f) for f in files]
    packages = {path.parent for path in paths if path.name == "__init__.py"}
    modules = {}
    for path in paths:
        if path.suffix != ".py" or path.parent not in packages:
            continue
        chain = [] if path.name == "__init__.py" else [path.stem]
        directory = path.parent
        while directory in packages:
            chain.insert(0, directory.name)
            directory = directory.parent
        modules[".".join(chain)] = str(path)
    return modules, packages


def _import_graph(root, files, modules, find):
    """{file: files it imports}; reports unparseable files and unguarded imports of absent first-party names."""
    by_path = {path: dotted for dotted, path in modules.items()}
    roots = {dotted.split(".")[0] for dotted in modules} | EXCLUDED_IMPORT_ROOTS
    trees, bound, graph = {}, {}, {}
    for relative in sorted(f for f in files if f.endswith(".py")):
        try:
            trees[relative] = ast.parse((root / relative).read_bytes(), filename=relative)
        except (SyntaxError, ValueError, OSError) as error:
            find("unparseable-python", relative, str(error)[:200])
    for relative, tree in trees.items():
        own = by_path.get(relative)
        for level, module, names, line, guarded in _imports(tree):
            target = module
            if level:
                if own is None:
                    continue
                package = own if relative.endswith("/__init__.py") else own.rpartition(".")[0]
                base = package.split(".") if package else []
                keep = len(base) - level + 1
                target = ".".join([*base[:keep], *([module] if module else [])]) if keep >= 0 else None
            if not target or target.split(".")[0] not in roots:
                continue
            reached, missing = graph.setdefault(relative, set()), None
            if target not in modules:
                missing = target
            else:
                path = modules[target]
                reached.add(path)
                if path not in bound:
                    bound[path] = set(_bound_names(trees[path].body)) if path in trees else {"*"}
                for name in names:
                    child = f"{target}.{name}"
                    if child in modules:
                        reached.add(modules[child])
                    elif name != "*" and bound[path].isdisjoint(("*", name)):
                        missing = child
            if missing and not guarded:
                find("unresolved-import", relative,
                     f"line {line} imports {missing}, which the runtime source does not contain")
    return graph


def _normalize(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def extension_folder_project(root, relative):
    """Whether relative is code/pyproject.toml of a built-in extension folder, which no wheel is built from."""
    parts = PurePosixPath(relative).parts
    return (len(parts) == 5 and parts[:2] == ("qorqut-code", "extensions") and parts[3:] == ("code", "pyproject.toml")
            and Path(root, *parts[:3], "extension.yaml").is_file())


def _projects(root, files, find):
    """({project name: pyproject}, {project name: {package data member: digest}})."""
    projects, assets, retained = {}, {}, set(files)
    for relative in sorted(f for f in files if PurePosixPath(f).name == "pyproject.toml"):
        if extension_folder_project(root, relative):
            continue
        try:
            data = tomllib.loads((root / relative).read_text())
        except (ValueError, OSError) as error:
            find("unparseable-metadata", relative, str(error)[:200])
            continue
        project_table = data.get("project", {})
        name = _normalize(project_table.get("name", ""))
        if project_table.get("name"):
            projects[name] = relative
        for table in ("scripts", "gui-scripts"):
            for script, target in project_table.get(table, {}).items():
                if "release_worker" in str(target) or script in _RELEASE_SCRIPTS:
                    find("development-entry-point", relative, f"{script} = {target}")
        setuptools = data.get("tool", {}).get("setuptools", {})
        where = setuptools.get("packages", {}).get("find", {}).get("where") or ["."]
        base = PurePosixPath(relative).parent / where[0]
        for package, patterns in setuptools.get("package-data", {}).items():
            if package == "*":
                continue
            for pattern in patterns:
                matched = (path.relative_to(root / base).as_posix()
                           for path in (root / base / package.replace(".", "/")).glob(pattern)
                           if path.is_file() or path.is_symlink())
                held = sorted(member for member in matched if (base / member).as_posix() in retained)
                assets.setdefault(name, {}).update((member, _file_digest(root / base / member)) for member in held)
                if not held and (package, pattern) not in BUILT_PACKAGE_DATA.get(name, {}):
                    find("missing-required-asset", relative, f"package-data {package}: {pattern} matches no file")
    return projects, assets


def audit(source, wheels=None, snapshot=None, required=REQUIRED_RUNTIME_ASSETS, allow=CORE_COMPONENTS,
          require_notice=True, environments=()):
    """The content report of a projected source and its first-party wheels; ValueError if the snapshot is broken."""
    snapshot = snapshot or load_snapshot()
    source = Path(source)
    manifest, manifest_sha = snapshot.validate_export(source)
    names = [c["name"] for c in manifest["components"]]
    components = _deepest_first(manifest["components"])
    findings = []

    def find(kind, path, detail=""):
        findings.append({"kind": kind, "path": path, "detail": detail})

    for component in manifest["components"]:
        if component["name"] not in allow:
            find("excluded-component", component["name"],
                 f"component at {component['destination']} is not in the native-core allowlist")
    for name in allow:
        if name not in names:
            find("missing-required-asset", name, "native-core component is absent from the source manifest")
    files = [relative for _, relative in _files(source)]
    modules, packages = _module_index(files)
    groups, notices = {}, []
    for relative in files:
        component = _owner(components, relative)
        if component is None:
            find("unowned-file", relative, "not inside any manifest component")
            continue
        path = PurePosixPath(relative)
        reason = exclusion(component["name"], relative[len(component["destination"]) + 1:])
        group = payload_group(relative, not packages.isdisjoint(path.parents))
        if reason:
            find("source-provenance" if reason in _PROVENANCE else "forbidden-path", relative, group or reason)
        elif group:
            find("optional-payload", relative, group)
            groups.setdefault(group, []).append(relative)
        if _NOTICE.match(path.name):
            notices.append(relative)
    if require_notice and not notices:
        find("missing-required-asset", "LICENSE",
             "no license or notice file exists in any component; the license decision is still open")
    for category, paths in required.items():
        for path in paths:
            if not os.path.lexists(source / path):
                find("missing-required-asset", path, category)
    projects, assets = _projects(source, files, find)
    graph = _import_graph(source, files, modules, find)
    for environment in map(Path, environments):
        for name in _RELEASE_SCRIPTS:
            if os.path.lexists(environment / "bin" / name):
                find("development-entry-point", f"{environment.name}/bin/{name}", "console script")
    report_wheels = [] if wheels is None else _audit_wheels(wheels, projects, assets, find)

    findings.sort(key=lambda f: (f["kind"], f["path"], f["detail"]))
    counts = Counter(f["kind"] for f in findings)
    coupling = {}
    for group, paths in sorted(groups.items()):
        members = {path for path in paths if path.endswith(".py")}
        coupling[group] = {"python_files": len(members), "retained_importers": sorted(
            importer for importer, targets in graph.items() if importer not in members and targets & members)}
    status = ("clean" if not findings else
              "blocked-by-known-optional-payload" if set(counts) == {"optional-payload"} else "failed")
    return {"format": 1, "policy": POLICY, "source_manifest_sha256": manifest_sha, "components": names,
            "files": len(files), "python_modules": len(modules), "wheels": report_wheels, "notices": sorted(notices),
            "status": status, "passed": not findings, "counts": dict(sorted(counts.items())),
            "optional_payload_groups": {group: len(paths) for group, paths in sorted(groups.items())},
            "optional_payload_coupling": coupling, "findings": findings,
            "note": "A clean result describes this content policy only. It does not qualify a package."}


def _wheel_reason(member):
    parts = PurePosixPath(member).parts
    if (not parts or member.startswith("/") or ".." in parts or "\\" in member
            or any(ord(character) < 32 for character in member)):
        return "unsafe-member"
    name = parts[-1]
    if not _TEST_DIRS.isdisjoint(parts):
        return "test-suite"
    if (name in _GIT_FILES and not member.startswith("qorqut_agentic/resources/")) or development_metadata(parts):
        return "development-metadata"
    if _test_case(name):
        return "test-case"
    if parts[0] in {"tools", "scripts", "deploy", "examples", "evaluations", *_PRIVATE_ROOTS}:
        return "development-deployment-tools"
    if (member.startswith("qorqut/release_worker/") and name not in _RELEASE_HELPERS
            or re.fullmatch(r"[^/]+\.data/scripts/(?:qorqut-)?release-worker", member)):
        return "release-executor"
    return None


def _entry_points(data, place, find):
    parser = configparser.ConfigParser(interpolation=None, delimiters=("=",))
    parser.optionxform = str
    try:
        parser.read_string(data.decode())
    except (configparser.Error, UnicodeDecodeError):
        find("development-entry-point", place, "unreadable entry points")
        return
    for section in parser.sections():
        for script, target in parser.items(section):
            if "release_worker" in target or script.strip() in _RELEASE_SCRIPTS:
                find("development-entry-point", place, f"{script.strip()} = {target.strip()}")


def _audit_wheels(wheels, projects, assets, find):
    if isinstance(wheels, (str, os.PathLike)):
        wheels = Path(wheels)
        wheels = wheels.glob("*.whl") if wheels.is_dir() else [wheels]
    report, built = [], set()
    for path in sorted(map(Path, wheels)):
        with zipfile.ZipFile(path) as archive:
            names = archive.namelist()
            for member, count in Counter(names).items():
                if count > 1:
                    find("invalid-wheel", f"{path.name}:{member}", "duplicate archive member")
            metadata = [n for n in names if re.fullmatch(r"[^/]+\.dist-info/METADATA", n)]
            lines = []
            if len(metadata) == 1:
                lines = archive.read(metadata[0]).decode(errors="replace").splitlines()
            else:
                find("invalid-wheel", path.name, "expected exactly one distribution METADATA file")
            project_name = next((line.split(":", 1)[1].strip() for line in lines
                                 if line.lower().startswith("name:")), "")
            for line in lines:
                if line.lower().startswith("requires-dist:"):
                    requirement = line.split(":", 1)[1].strip()
                    needed = _normalize(re.split(r"[\s;<>=!~\[(]", requirement, maxsplit=1)[0])
                    if _family(needed):
                        find("excluded-component", path.name, "requires " + needed)
            key = _normalize(project_name)
            if _family(key):
                find("excluded-component", path.name, f"wheel built for excluded component {project_name}")
            elif key not in projects:
                find("unexpected-wheel", path.name, f"{project_name or 'no project name'} is not built from any "
                                                    "pyproject in the runtime source")
            else:
                if key in built:
                    find("invalid-wheel", path.name, "multiple wheels for the same first-party project")
                built.add(key)
            for member in names:
                place = f"{path.name}:{member}"
                if reason := _wheel_reason(member):
                    find("forbidden-path", place, reason)
                elif group := payload_group(member, True):
                    find("optional-payload", place, group)
                if member.endswith(".dist-info/entry_points.txt"):
                    _entry_points(archive.read(member), place, find)
            for member in BUILT_PACKAGE_DATA.get(key, {}).values():
                if not any(name == member or (member.endswith("/") and name.startswith(member)) for name in names):
                    find("missing-required-asset", f"{path.name}:{member}", "the wheel lacks a file its build must add")
            for member, expected in assets.get(key, {}).items():
                if member not in names:
                    find("missing-required-asset", f"{path.name}:{member}",
                         "package data present in the runtime source is absent from the wheel")
                elif _digest(archive.read(member)) != expected:
                    find("changed-runtime-asset", f"{path.name}:{member}",
                         "packaged resource differs from the verified source")
            report.append({"name": path.name, "sha256": _file_digest(path), "project": project_name,
                           "members": len(names)})
    for key in sorted(set(projects) - built):
        find("missing-required-asset", projects[key], "first-party wheel is absent: " + key)
    return report


def audit_prepared(prepared, **kwargs):
    """Audit a prepare-local.py output: its src, its wheels and the console scripts of its environments."""
    prepared = Path(prepared)
    wheels = prepared / "wheels"
    return audit(prepared / "src", wheels if wheels.is_dir() else None,
                 environments=sorted(p for p in prepared.glob("*venv") if p.is_dir()), **kwargs)


def summary(record):
    keys = ("policy", "origin_manifest_sha256", "manifest_sha256", "retained_files", "retained_bytes",
            "excluded_files", "excluded_bytes", "excluded_by_reason", "excluded_by_component")
    return {**{key: record[key] for key in keys},
            "components_kept": [c["name"] for c in record["components"]],
            "components_removed": [c["name"] for c in record["components_removed"]],
            "modified": [{key: change[key] for key in ("path", "edit")} for change in record["modified"]]}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.partition("\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    projecting = commands.add_parser("project", help="write the runtime subset of an export to a new directory")
    projecting.add_argument("--source", required=True)
    projecting.add_argument("--output", required=True)
    projecting.add_argument("--report", required=True,
                            help="new private file for the full exclusion/edit/provenance report")
    auditing = commands.add_parser("audit", help="audit a projected source and its wheels")
    subject = auditing.add_mutually_exclusive_group(required=True)
    subject.add_argument("--source")
    subject.add_argument("--prepared")
    auditing.add_argument("--wheels")
    auditing.add_argument("--report")
    options = parser.parse_args(argv)
    try:
        status = 0
        if options.command == "project":
            _check_locations(options.source, options.output, options.report)
            record = project(options.source, options.output, report_path=options.report)
            shown = {**summary(record), "report_sha256": _write_private(options.report, _pretty(record))}
        else:
            if options.prepared and options.wheels:
                raise ValueError("--wheels applies to --source only")
            if options.report:
                report = _unlinked(options.report, "Audit report")
                if os.path.lexists(options.report):
                    raise ValueError("Audit report must be a new file")
                for tree in (options.prepared or options.source, options.wheels):
                    if tree and _overlaps(report, _unlinked(tree, "Audit input")):
                        raise ValueError("Audit report must be outside the audited payload")
            result = audit_prepared(options.prepared) if options.prepared else audit(options.source, options.wheels)
            if options.report:
                _write_private(options.report, _pretty(result))
            shown = {k: v for k, v in result.items() if k not in {"findings", "optional_payload_coupling"}}
            status = 0 if result["passed"] else 1
        print(json.dumps(shown, indent=2, sort_keys=True))
        return status
    except (ValueError, OSError, zipfile.BadZipFile) as error:
        print(f"runtime_source: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
