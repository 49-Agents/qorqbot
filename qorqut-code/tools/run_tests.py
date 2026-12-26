#!/usr/bin/env python3
"""Run the Qorqut test suites in a few long-lived worker processes.

The suite is split into test FILES, and the files are assigned to a small number of worker
processes, balanced by the timing cache in ``~/.cache/qorqut-tests/times.json`` (slowest file
first, greedy to the least loaded worker), so the imports, the catalog and the schema caches a
process builds stay warm for all the files it runs. One worker loads its files with unittest's
own loader with the suite folder as the top-level directory (imports work exactly as with
``unittest discover``) and runs them in one ``TextTestRunner``.

    python3 qorqut-code/tools/run_tests.py [--suite app|system|tools|distribution|context|ci|email|telegram|dashboard|all]
        [--jobs N] [--changed [BASE]] [--list] [-k PATTERN] [--serial] [--per-file] [--no-cache] [--python PATH]
        [--installed] [--require-browser]

Options:
  --suite     Which suite to run (default: app). ``all`` runs every suite in turn.
  --jobs N    Worker processes to run in parallel (default: max(1, min(6, cpu_count - 2))).
  --changed   Only the test files affected by the change under test: ``git diff --name-only
              BASE...HEAD`` plus uncommitted (staged, unstaged and untracked) changes. BASE
              defaults to ``origin/dev`` and may be given as ``--changed BASE``. A changed test
              file selects itself and, for email and telegram tests that double as helpers, its
              importers;
              a changed first-party module (qorqut, qorqut_operations, qorqut_context,
              qorqut_agentic, qorqut_system, qorqut_docs_versioning, engine_email and the
              built-in extension packages, or a helper module of a suite folder) selects the test
              files whose static import closure reaches it; a changed engine_email module also
              selects the whole email suite and the host's mail tests, because the host launches
              the engine by name, not by import; a changed qorqut_telegram module also selects
              the whole telegram suite, because the host loads the extension's code folder and
              calls it by name; other changes map by a small table
              (``qorqut-code/dashboard/**`` to the dashboard Node tests, ``qorqut-agentic
              .../resources/defaults/**`` to test files with skill/role/catalog/agentic in their
              name, docs-only and CI configuration to nothing, this runner itself to its own unit
              tests, another suite's test file to nothing for the suites not being run), and any
              change the table does not know selects every file of the suite, because an
              unclassified change must get coverage, not silently skip it (tools/ci/changes.py
              follows the same rule). Limit: a changed app test file does not select the other app
              tests that import it, for example test_mail_engine_arrivals.py, which
              test_mail_carry_over.py imports.
  --list      Print the selection with reasons and exit without running anything.
  -k PATTERN  Keep only the selected files whose name matches PATTERN (glob or substring,
              case-insensitive). May be repeated.
  --serial    One process for the whole suite (the way CI ran it).
  --per-file  One process per file (isolation; the slow form, for debugging a single file).
  --no-cache  Do not write compiled bytecode (children run with -B instead of
              -X pycache_prefix=~/.cache/qorqut-tests/pycache).
  --python    Interpreter for the worker processes (default: $QORQUT_TEST_PYTHON, else the venv
              of tools/test_env.py at ~/.cache/qorqut-tests/venv, else this interpreter).
  --installed The packages are already installed in the interpreter's environment (as CI has
              them): the workers run with ``-I``, the isolation the old CI line gave, so every
              PYTHON* variable is ignored for their own imports, and no PYTHONPATH comes from
              source_paths(). The inherited environment is otherwise kept: tests that start host
              processes hand it on, and CI sets PYTHONPATH to the tests folder for exactly that.
  --require-browser
              Fail the dashboard suite (exit 1) when Playwright with its Chromium or a command-line
              Chrome is missing or broken, when a case was skipped for lack of a browser, or when no
              dashboard file was selected. Off by default: without it such cases only skip. It needs
              --suite dashboard or all, and --list ignores it.

Each worker writes a machine-readable result file (per test: file, id, outcome, seconds; per file:
seconds) into the run directory under ``~/.cache/qorqut-tests/runs/<UTC timestamp>/``; the parent
merges them and caches positive times for successful files that ran tests. The summary lists the
totals, wall time, every failure with its first error line and the slowest files and tests. Exit
status: 1 when a test failed, the run was incomplete or errored, or a suite run without --changed
and -k has no test file at all; 2 on a usage or environment error, else 0. Live reports are
provisional until the worker result or TAP totals arrive.

The dashboard suite runs ``node --test --test-concurrency=<jobs>`` on
qorqut-code/dashboard/tests/*.test.js (or the selection) and reports its failures from the TAP
stream. It counts the cases skipped for lack of a browser: those whose skip gives no reason or names
Playwright, Chromium, Chrome or a browser. The test caches (QORQUT_TEST_NO_TEMPLATE, QORQUT_TEST_NO_DB_TEMPLATE,
QORQUT_DISABLE_LOAD_CACHE) and every other environment variable are passed to the workers
unchanged; only the source mode replaces the PYTHON* variables (see --installed above).
"""
from __future__ import annotations

import argparse
import ast
from collections import Counter, deque
import fnmatch
import functools
import importlib.util
import json
import math
import os
from pathlib import Path
import re
import runpy
import shutil
import statistics
import subprocess
import sys
import threading
import time
import traceback
import unittest

REPO_ROOT = Path(__file__).resolve().parents[2]
CACHE_HOME = Path.home() / ".cache" / "qorqut-tests"
TIMES_PATH = CACHE_HOME / "times.json"
IMPORTS_PATH = CACHE_HOME / "imports.json"
IMPORTS_FORMAT = 3  # 1 lacked the engine_email package root; 2 did not record the set of scanned files.
RUNS_DIR = CACHE_HOME / "runs"
PYCACHE_DIR = CACHE_HOME / "pycache"

SUITES = {  # suite name -> (test folder relative to the repository root, kind)
    "app": ("qorqut-code/app/tests", "python"),
    "system": ("qorqut-system/tests", "python"),
    "tools": ("qorqut-code/tools/tests", "python"),
    "distribution": ("qorqut-code/tools/distribution/tests", "python"),
    "context": ("qorqut-code/qorqut-context/tests", "python"),
    "ci": ("qorqut-code/tools/ci/tests", "python"),
    "email": ("services/email-engine/tests", "python"),
    "telegram": ("qorqut-code/extensions/telegram/tests", "python"),
    "dashboard": ("qorqut-code/dashboard/tests", "node"),
}
SUITE_ORDER = ("app", "system", "tools", "distribution", "context", "ci", "email", "telegram", "dashboard")
TEST_PATTERN = "test*.py"      # unittest discover's default pattern
NODE_PATTERN = "*.test.js"
EMAIL_PACKAGE = "services/email-engine/engine_email"
# Host tests of the engine's contract. The last two start the whole service, which launches the engine.
# A host test that starts the whole service with no visible sign of the engine is not found by
# test_host_test_lists.py.
EMAIL_HOST_TESTS = ("test_mail_", "test_fastmail_", "test_google_gmail_", "test_google_contract.py",
                    "test_google_setup.py", "test_extension_contract_parts.py",
                    "test_server_first_start.py", "test_managed_retire_contract_retired.py")
TELEGRAM_PACKAGE = "qorqut-code/extensions/telegram/code/qorqut_telegram"
# Host tests that load the Telegram extension by name while they run, so no import edge reaches them.
# Observed one file at a time: each of these loads qorqut_telegram during its run, and a Telegram code
# edit would miss them. A test may load the extension and unload it again, so it need not be present in
# sys.modules at the end. Same form as EMAIL_HOST_TESTS; tests that only mention the name are not here.
# A test outside the observed set, or one that loads Telegram only in an isolated child process, would
# not be found.
TELEGRAM_HOST_TESTS = ("test_managed_retire_contract_retired.py", "test_retired_storage.py",
                       "test_server_first_start.py", "test_telegram_carry_over.py",
                       "test_telegram_history_composition.py", "test_telegram_retained.py",
                       "test_telegram_tables.py", "test_telegram_tables_migration.py",
                       "test_trace_records.py")
AGENTIC_DEFAULTS = "qorqut-agentic/src/qorqut_agentic/resources/defaults/"
AGENTIC_NAME_WORDS = ("skill", "role", "catalog", "agentic")
PROGRESS_TAG = "@file "
CHROME_COMMANDS = ("google-chrome", "chromium", "chromium-browser")  # the names the dashboard tests try
BROWSER_SKIP = re.compile(r"playwright|chromium|chrome|browser", re.IGNORECASE)
# The dashboard tests load Playwright and find its browser in this way.
PLAYWRIGHT_CHECK = """
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright')
const browser = process.env.CHROME_PATH || chromium.executablePath()
if (!require('fs').existsSync(browser)) throw Error('no browser at ' + browser)
"""
MAX_PRINTED_FAILURES = 50

TOOLS_DIR = Path(__file__).resolve().parent
CLIENT_GUARD = "qorqut-code/app/tests/no_real_clients.py"  # every python worker loads it first
RUNNER_FILE = Path(__file__).resolve().relative_to(REPO_ROOT).as_posix()
DASHBOARD_FILE_SECONDS = 300   # the slowest file takes under a minute; a file that never ends must not stop the suite


def _load_test_env():
    """Load the shared source and interpreter helpers from tools/test_env.py.

    The tools folder goes on sys.path only for this import: workers started with ``-I`` (--installed) do not
    have their script directory there, and the runner's unit tests import this file from another folder.
    """
    added = str(TOOLS_DIR) not in sys.path
    if added:
        sys.path.insert(0, str(TOOLS_DIR))
    try:
        import test_env
    finally:
        if added:
            sys.path.remove(str(TOOLS_DIR))
    return test_env


_test_env = _load_test_env()
_test_env_source_paths = _test_env.source_paths


class RunnerError(Exception):
    """A usage or environment problem the caller can fix."""


# --------------------------------------------------------------------------- shared helpers

def source_paths(repo_root):
    """The checkout's first-party source directories, in import order (tools/test_env.py)."""
    return [str(Path(path)) for path in _test_env_source_paths(repo_root)]


def default_jobs():
    return max(1, min(6, (os.cpu_count() or 2) - 2))


def measured_seconds(value):
    """Accept legacy numeric strings. Use zero for an unknown duration in a file report."""
    if isinstance(value, bool):
        return 0.0
    try:
        seconds = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return seconds if seconds > 0 and math.isfinite(seconds) else 0.0


def positive_times(times):
    return {name: seconds for name, value in times.items() if (seconds := measured_seconds(value)) > 0}


def load_times():
    try:
        data = json.loads(TIMES_PATH.read_text())
        if isinstance(data, dict) and isinstance(data.get("files"), dict):
            return positive_times(data["files"])
    except (OSError, ValueError):
        pass
    return {}


def save_times(times):
    CACHE_HOME.mkdir(parents=True, exist_ok=True)
    temporary = TIMES_PATH.with_suffix(".tmp")
    temporary.write_text(json.dumps({"format": 1, "files": times}, indent=1, sort_keys=True))
    temporary.replace(TIMES_PATH)


def relpath(path, repo_root):
    """A repository-relative path in forward-slash form: the key of times.json and of the graph."""
    return Path(path).resolve().relative_to(Path(repo_root).resolve()).as_posix()


def suite_files(suite_name, repo_root):
    """The test files of one suite, sorted (python: unittest discover's pattern, node: *.test.js)."""
    folder, kind = SUITES[suite_name]
    directory = Path(repo_root) / folder
    if not directory.is_dir():
        raise RunnerError("no test folder %s for suite %s" % (folder, suite_name))
    pattern = NODE_PATTERN if kind == "node" else TEST_PATTERN
    return sorted("%s/%s" % (folder, name) for name in os.listdir(directory)
                  if fnmatch.fnmatch(name, pattern))


def file_name(path):
    return path.rsplit("/", 1)[-1]


def keep_matching(selection, patterns):
    """-k filtering: a file survives when any pattern is a glob or substring of its name."""
    if not patterns:
        return dict(selection)

    def matches(path):
        return any(fnmatch.fnmatch(file_name(path), pattern) or pattern.lower() in path.lower()
                   for pattern in patterns)

    return {path: reason for path, reason in selection.items() if matches(path)}


# --------------------------------------------------------------------------- selection (--changed)

def closure_roots(repo_root):
    """Dotted package name -> package directory for the first-party trees the graph scans."""
    root = Path(repo_root)
    roots = {
        "qorqut": root / "qorqut-code" / "app" / "qorqut",
        "qorqut_operations": root / "qorqut-code" / "qorqut-operations" / "qorqut_operations",
        "qorqut_context": root / "qorqut-code" / "qorqut-context" / "qorqut_context",
        "qorqut_agentic": root / "qorqut-agentic" / "src" / "qorqut_agentic",
        "qorqut_system": root / "qorqut-system" / "src" / "qorqut_system",
        "qorqut_docs_versioning": root / "dependencies" / "document-history" / "src" / "qorqut_docs_versioning",
        "engine_email": root / EMAIL_PACKAGE,
    }
    extensions = root / "qorqut-code" / "extensions"
    if extensions.is_dir():
        for package_dir in sorted(extensions.glob("*/code/*")):
            if package_dir.is_dir() and (package_dir / "__init__.py").is_file():
                roots.setdefault(package_dir.name, package_dir)
    return roots


STATEMENT_FIELDS = ("body", "orelse", "finalbody", "handlers", "cases")


def import_statements(tree):
    """Every import statement of a module, wherever it stands (if/try/with/function bodies...)."""
    queue = deque(tree.body)
    while queue:
        node = queue.popleft()
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            yield node
        for field in STATEMENT_FIELDS:
            block = getattr(node, field, None)
            if isinstance(block, list):
                queue.extend(block)


class ImportScan:
    """The static import graph of one checkout: which file imports which file.

    Nodes are the ``*.py`` files of the first-party package trees and of the suite folders; edges
    come from ``import`` and ``from ... import ...`` statements parsed with ast. The first-party
    package roots (qorqut, qorqut_operations, ... and the built-in extension packages) resolve
    dotted names; the suite folders resolve top-level module names, the way unittest discover
    imports test files and their helper modules. Parsed edges are cached under
    ``~/.cache/qorqut-tests/imports.json`` by each file's mtime and size, so a second run only
    parses what changed. An added, removed or renamed file can change what an unchanged import
    resolves to, so the cache counts only for exactly the same set of scanned files.
    """

    def __init__(self, repo_root, suite_names, use_cache=True):
        self.repo = Path(repo_root).resolve()
        self.roots = closure_roots(self.repo)
        self.suite_folders = [self.repo / SUITES[name][0] for name in suite_names
                              if SUITES[name][1] == "python"]
        self._known = set()       # absolute posix paths of every scanned file
        self._keys = {}           # absolute Path -> repository-relative key
        self.edges = {}           # key -> sorted keys it imports
        self.reverse = {}         # key -> keys importing it
        files = []
        for root in list(self.roots.values()) + self.suite_folders:
            if not root.is_dir():
                continue
            for path in sorted(root.rglob("*.py")):
                if path.as_posix() not in self._known:
                    self._known.add(path.as_posix())
                    self._keys[path] = relpath(path, self.repo)
                    files.append(path)
        scanned = sorted(self._keys.values())
        cached = self._load_cache(scanned) if use_cache else {}
        changed = False
        for path in files:
            key = self._keys[path]
            status = path.stat()
            entry = cached.get(key)
            if entry and entry[0] == status.st_mtime_ns and entry[1] == status.st_size:
                self.edges[key] = list(entry[2])
                continue
            self.edges[key] = sorted(set(self._imports_of(path)))
            cached[key] = [status.st_mtime_ns, status.st_size, self.edges[key]]
            changed = True
        for source, targets in self.edges.items():
            for target in targets:
                self.reverse.setdefault(target, []).append(source)
        if use_cache and changed:
            self._save_cache(cached)

    @staticmethod
    def _load_cache(scanned):
        try:
            data = json.loads(IMPORTS_PATH.read_text())
            if (isinstance(data, dict) and data.get("format") == IMPORTS_FORMAT
                    and isinstance(data.get("files"), dict) and sorted(data["files"]) == scanned
                    and all(isinstance(entry, list) and len(entry) == 3 and isinstance(entry[2], list)
                            for entry in data["files"].values())):
                return data["files"]
        except (OSError, ValueError):
            pass
        return {}

    @staticmethod
    def _save_cache(files):
        try:
            CACHE_HOME.mkdir(parents=True, exist_ok=True)
            temporary = IMPORTS_PATH.with_suffix(".tmp")
            temporary.write_text(json.dumps({"format": IMPORTS_FORMAT, "files": files}, sort_keys=True))
            temporary.replace(IMPORTS_PATH)
        except OSError:
            pass

    # -- name resolution -----------------------------------------------------------------

    def _file(self, path):
        return path.as_posix() in self._known

    def _walk(self, directory, parts):
        """Resolve parts (a dotted path without its root package) inside directory, level by level."""
        files = []
        for index, part in enumerate(parts):
            package_init = directory / part / "__init__.py"
            module = directory / (part + ".py")
            if self._file(package_init):
                files.append(package_init)
                directory = directory / part
            elif self._file(module):
                if index < len(parts) - 1:
                    return None            # a plain module has no submodules
                files.append(module)
                return files
            else:
                return None
        return files

    def _resolve(self, dotted):
        """The files a dotted module name stands for (every package __init__ on the way)."""
        parts = [part for part in dotted.split(".") if part]
        if not parts:
            return []
        if parts[0] in self.roots:
            root = self.roots[parts[0]]
            files = [root / "__init__.py"] if self._file(root / "__init__.py") else []
            walked = self._walk(root, parts[1:])
            return files + (walked or [])
        for folder in self.suite_folders:
            walked = self._walk(folder, parts)
            if walked is not None:
                return walked
        return []

    def _package_of(self, path):
        """The dotted name of the package containing path, for relative imports (None at top level)."""
        for name, root in self.roots.items():
            try:
                relative = path.relative_to(root)
            except ValueError:
                continue
            directories = relative.parts[:-1]
            return ".".join((name,) + directories)
        return None

    def _from_names(self, module_files, names):
        """Submodule files for ``from MODULE import name, ...`` (symbols resolve to MODULE itself)."""
        extra = []
        if module_files and module_files[-1].name == "__init__.py":
            parent = module_files[-1].parent
            for name in names:
                extra.extend(self._walk(parent, [name]) or [])
        return extra

    # -- graph building ------------------------------------------------------------------

    def _imports_of(self, path):
        try:
            tree = ast.parse(path.read_text())
        except (OSError, SyntaxError, ValueError):
            return []
        targets = set()
        for node in import_statements(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    targets.update(self._resolve(alias.name))
            else:
                targets.update(self._from_import(path, node))
        return [self._keys[target] for target in targets if target in self._keys]

    def _from_import(self, path, node):
        names = [alias.name for alias in node.names]
        if node.level == 0:
            files = self._resolve(node.module or "")
            return files + self._from_names(files, names)
        package = self._package_of(path)
        if not package:
            return []               # a top-level test module has no package to be relative to
        parts = package.split(".")
        if node.level - 1 > len(parts):
            return []
        base = parts[:len(parts) - (node.level - 1)]
        if node.module:
            files = self._resolve(".".join(base + node.module.split(".")))
            return files + self._from_names(files, names)
        files = self._resolve(".".join(base))
        return files + self._from_names(files, names)

    # -- queries -------------------------------------------------------------------------

    def importers_of(self, keys):
        """Every file that imports any of keys, transitively (including keys itself)."""
        visited = set(keys)
        queue = deque()
        for key in keys:
            queue.extend(self.reverse.get(key, []))
        while queue:
            current = queue.popleft()
            if current in visited:
                continue
            visited.add(current)
            queue.extend(self.reverse.get(current, []))
        return visited

    def in_scanned_trees(self, path):
        """Whether a path (absolute, or repository-relative) lies inside a tree the graph scanned."""
        path = Path(path)
        absolute = path if path.is_absolute() else self.repo / path
        for root in list(self.roots.values()) + self.suite_folders:
            if root == absolute or root in absolute.parents:
                return True
        return False


@functools.cache
def _documentation_paths():
    """Load CI's allowlist only for change selection, independent of the worker import path."""
    changes = TOOLS_DIR / "ci" / "changes.py"
    if not changes.is_file():
        # A standalone copy of the runner cannot safely exclude any documentation.
        return (), ()
    rules = runpy.run_path(str(changes))
    return rules["DOC_FILES"], rules["DOCS"]


def is_document(path):
    files, directories = _documentation_paths()
    return path in files or path.startswith(directories)


def all_suite_files(repo_root):
    """Every test file of every suite, to tell another suite's file from an unrelated change."""
    files = set()
    for name in SUITE_ORDER:
        try:
            files.update(suite_files(name, repo_root))
        except RunnerError:
            continue
    return files


def email_consumers(scan, candidates):
    """The supervisor launches python -m engine_email. Host contracts also use stand-ins."""
    hosts = ["qorqut-code/app/qorqut/mail_engine/supervisor.py"]
    hosts.extend(name for name in candidates if name.startswith(SUITES["app"][0] + "/")
                 and file_name(name).startswith(EMAIL_HOST_TESTS))
    reached = scan.importers_of(hosts)
    return [name for name in candidates if name.startswith(SUITES["email"][0] + "/") or name in reached]


def select_for_changed(changed, repo_root, suite_names, use_cache=True):
    """Map a list of repository-relative changed paths to the affected test files with reasons."""
    selected = {}
    candidates = []
    for name in suite_names:
        candidates.extend(suite_files(name, repo_root))
    if not candidates:
        return selected
    candidate_set = set(candidates)
    other_suites = all_suite_files(repo_root) - candidate_set

    def select(reason, files):
        for path in files:
            selected.setdefault(path, reason)

    scan = ImportScan(repo_root, [name for name in suite_names if SUITES[name][1] == "python"],
                      use_cache=use_cache)
    for path in changed:
        path = path.strip()
        if not path or is_document(path) or path.startswith(".github/"):
            continue                # documentation and CI configuration are not inputs of any test
        if path in candidate_set:
            select("changed test file", [path])
            if any(path.startswith(SUITES[name][0] + "/") for name in ("email", "telegram")):
                # Some test*.py files provide fixtures, with or without tests of their own.
                select("imports %s" % path, candidate_set & scan.importers_of([path]))
        elif path in other_suites:
            continue                # a test file of a suite this run does not include
        elif path == RUNNER_FILE:
            select("the runner's own tests (loaded from the file, not imported)",
                   [name for name in candidates if file_name(name) == "test_run_tests.py"])
        elif path.endswith(".py") and scan.in_scanned_trees(path):
            key = relpath(Path(repo_root) / path, repo_root)
            if key not in scan.edges:
                # A removed module is not in the graph any more; its former importers must still run.
                select("removed or unscanned module: %s" % path, candidates)
                continue
            reached = scan.importers_of([key])
            select("imports %s" % path, sorted(name for name in candidates if name in reached))
            if key.startswith(EMAIL_PACKAGE + "/"):
                select("email engine change: %s" % path, email_consumers(scan, candidates))
            if key.startswith(TELEGRAM_PACKAGE + "/"):
                # The host loads the extension's code folder and calls the package by name, not by import:
                # the static graph above cannot see every user, so the whole telegram suite runs, and the
                # app tests observed to load the package are kept even when no import edge reaches them.
                select("telegram extension change: %s" % path,
                       [name for name in candidates if name.startswith(SUITES["telegram"][0] + "/")
                        or file_name(name) in TELEGRAM_HOST_TESTS])
        elif path.startswith("qorqut-code/dashboard/"):
            select("dashboard change",
                   [name for name in candidates if name.startswith(SUITES["dashboard"][0] + "/")])
        elif path.startswith(AGENTIC_DEFAULTS):
            select("agentic defaults change (%s)" % path,
                   [name for name in candidates if any(word in file_name(name).lower()
                                                       for word in AGENTIC_NAME_WORDS)])
        else:
            # An unclassified change must get coverage, not silently skip it (as tools/ci/changes.py).
            select("unmapped change: %s" % path, candidates)
    return dict(sorted(selected.items()))


def git_changed_paths(base, repo_root=REPO_ROOT):
    """Repository-relative changed paths: BASE...HEAD plus staged, unstaged and untracked work."""
    def git(*arguments):
        result = subprocess.run(["git", "-C", str(repo_root), *arguments],
                                capture_output=True, text=True)
        if result.returncode != 0:
            raise RunnerError("git %s failed: %s" % (" ".join(arguments), result.stderr.strip()))
        return [line for line in result.stdout.splitlines() if line.strip()]

    paths = []
    # No rename detection: both the old and the new path are affected after a move (as tools/ci/changes.py).
    for name in git("diff", "--name-only", "--no-renames", "%s...HEAD" % base) \
            + git("diff", "--name-only", "--no-renames") \
            + git("diff", "--name-only", "--no-renames", "--cached") \
            + git("ls-files", "--others", "--exclude-standard"):
        if name not in paths:
            paths.append(name)
    return paths


# --------------------------------------------------------------------------- sharding

def estimated_times(files, times):
    """Use the selected files' positive median, then the global median, then equal weights."""
    known = positive_times(times)
    selected = [known[name] for name in files if name in known]
    median = statistics.median(selected or known.values()) if known else 1.0
    return {name: known.get(name, median) for name in files}


def plan_shards(files, times, jobs):
    """Spread files over jobs workers: cached seconds, longest first, greedy to the least loaded.

    Each worker's files stay in alphabetical order, the order ``unittest discover`` uses.
    """
    if not files:
        return []
    jobs = max(1, min(jobs, len(files)))
    estimate = estimated_times(files, times)
    order = sorted(files, key=lambda name: (-estimate[name], name))
    loads = [0.0] * jobs
    groups = [[] for _ in range(jobs)]
    for name in order:
        worker = min(range(jobs), key=lambda index: (loads[index], len(groups[index]), index))
        groups[worker].append(name)
        loads[worker] += estimate[name]
    return [sorted(group) for group in groups if group]


# --------------------------------------------------------------------------- worker process

class RecordingResult(unittest.TextTestResult):
    """A TestResult that records id, outcome, seconds and the first error line of every test."""

    def __init__(self, stream=None, descriptions=None, verbosity=None, durations=None):
        super().__init__(stream, descriptions, verbosity)
        self.records = []
        self._current = None
        self.pending_files = []
        self._reported_records = 0
        self.client_starts = None  # file -> the clients it tried to start

    def _fail_client_starts(self, filename):
        names = self.client_starts(filename) if self.client_starts else []
        if not names:
            return
        test = _client_start(Path(filename).stem)
        detail = "tried to start %s while this file ran, or in the set-up of the next file (arguments left out)" % ", ".join(sorted(set(names)))
        self.failures.append((test, detail + "\n"))
        self.records.append({"id": test.id(), "outcome": "failed", "seconds": 0.0, "detail": detail})

    def _report_files(self):
        # The enclosing suite can tear down the last class/module at the start of another
        # file or at the end of the run. Wait for the next setup/test before closing a file.
        # Any further files already queued were empty, so only the first gets these records.
        for record, on_complete in self.pending_files:
            self._fail_client_starts(record["file"])
            rows = self.records[self._reported_records:]
            for row in rows:
                row["file"] = record["file"]  # Two files may collect the very same test ID.
            record.update(python_outcomes(rows))
            self._reported_records = len(self.records)
            on_complete(record)
        self.pending_files.clear()

    def stopTestRun(self):
        self._report_files()
        super().stopTestRun()

    @staticmethod
    def first_line(exc_type, exc_value):
        text = "".join(traceback.format_exception_only(exc_type, exc_value)).strip()
        return text.splitlines()[0] if text else (exc_type.__name__ if exc_type else "error")

    def startTest(self, test):
        self._report_files()
        super().startTest(test)
        self._current = {"id": test.id(), "outcome": "passed", "seconds": 0.0, "detail": None,
                         "_start": time.monotonic()}

    def stopTest(self, test):
        super().stopTest(test)
        record, self._current = self._current, None
        if record is not None:
            record["seconds"] = round(time.monotonic() - record.pop("_start"), 3)
            self.records.append(record)

    def _mark(self, test, outcome, err=None):
        if self._current is not None:
            # Keep the first failure for this parent. TextTestResult still gets every event
            # (including later subtests and cleanups) for the full tracebacks in the log.
            if self._current["outcome"] in ("failed", "error", "unexpected_success"):
                return
            self._current["outcome"] = outcome
            if err is not None:
                self._current["detail"] = self.first_line(err[0], err[1])
        else:
            # Class and module level errors never pass through startTest/stopTest.
            identifier = test.id() if hasattr(test, "id") else str(test)
            if not identifier.startswith(("tearDownClass (", "tearDownModule (")):
                self._report_files()  # setup failed or skipped before the first test
            detail = self.first_line(err[0], err[1]) if err is not None else None
            self.records.append({"id": identifier, "outcome": outcome, "seconds": 0.0,
                                 "detail": detail})

    def addSuccess(self, test):
        super().addSuccess(test)
        self._mark(test, "passed")

    def addFailure(self, test, err):
        super().addFailure(test, err)
        self._mark(test, "failed", err)

    def addError(self, test, err):
        super().addError(test, err)
        self._mark(test, "error", err)

    def addSkip(self, test, reason):
        super().addSkip(test, reason)
        self._mark(test, "skipped")

    def addExpectedFailure(self, test, err):
        super().addExpectedFailure(test, err)
        self._mark(test, "expected_failure")

    def addUnexpectedSuccess(self, test):
        super().addUnexpectedSuccess(test)
        self._mark(test, "unexpected_success")

    def addSubTest(self, test, subtest, err):
        super().addSubTest(test, subtest, err)
        if err is not None and self._current is not None and self._current["id"] == test.id():
            outcome = "failed" if issubclass(err[0], test.failureException) else "error"
            self._mark(test, outcome, err)


def worker_streams():
    """Keep a private line for the progress protocol; tests print to stderr, the worker log."""
    protocol_fd = os.dup(1)
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    return os.fdopen(protocol_fd, "w", buffering=1, encoding="utf-8")


def load_file_suite(loader, module_name):
    """One file's tests with a load error message, or (suite, None) when the file imports."""
    try:
        return loader.loadTestsFromName(module_name), None
    except Exception as error:      # a file that fails to load must not take the worker down
        message = RecordingResult.first_line(type(error), error)
        return unittest.TestSuite(), message


def python_outcomes(records):
    """Count each parent once. Fixture records add errors or skips without starting a test."""
    outcomes = Counter(record["outcome"] for record in records)
    return {"failures": outcomes["failed"], "errors": outcomes["error"], "skipped": outcomes["skipped"],
            "expected_failures": outcomes["expected_failure"],
            "unexpected_successes": outcomes["unexpected_success"]}


class TimedFileSuite(unittest.TestSuite):
    """A file's tests run as one child of the worker's single TextTestRunner."""

    def __init__(self, filename, suite, on_complete):
        super().__init__([suite])
        self.filename = filename
        self.on_complete = on_complete
        self.record = None

    def run(self, result, debug=False):
        started = time.monotonic()
        before_tests = result.testsRun
        try:
            return super().run(result, debug)
        finally:
            self.record = {
                "file": self.filename,
                "seconds": round(time.monotonic() - started, 3),
                "tests": result.testsRun - before_tests,
            }
            result.pending_files.append((self.record, self.on_complete))


def load_client_guard():
    """Protect this worker from real Claude and Codex clients, before any product module and any test file."""
    early = sorted(name for name in sys.modules if name.startswith("qorqut") or name.split(".")[0] == "engine_email")
    if early:
        raise RunnerError("the client guard comes too late: %s already loaded" % ", ".join(early))
    path = REPO_ROOT / CLIENT_GUARD
    if not path.is_file():
        raise RunnerError("no client guard at %s; tests do not run without it" % CLIENT_GUARD)
    spec = importlib.util.spec_from_file_location("no_real_clients", path)
    guard = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = guard  # a test file's own import line finds this one
    spec.loader.exec_module(guard)
    return guard


def run_worker(plan_path):
    """Load the plan's files with unittest's loader and run them in one TextTestRunner."""
    plan = json.loads(Path(plan_path).read_text())
    protocol = worker_streams()
    folder = REPO_ROOT / plan["folder"]

    # Imports must work as with `unittest discover`: the suite folder is the top-level directory,
    # and the tools folder this script lives in (sys.path[0] in script mode) must not be on it.
    here = str(Path(__file__).resolve().parent)
    if sys.path and os.path.abspath(sys.path[0] or ".") == here:
        sys.path.pop(0)
    if str(folder) not in sys.path:
        sys.path.insert(0, str(folder))

    guard = load_client_guard()
    loader = unittest.TestLoader()
    runner = unittest.TextTestRunner(stream=sys.stderr, verbosity=1, resultclass=RecordingResult)
    file_records = []

    def file_done(record):
        file_records.append(record)
        protocol.write("%s%s\n" % (PROGRESS_TAG, json.dumps(record)))

    file_suites = []
    started_on_load = {}
    for name in plan["files"]:
        module_name = Path(name).stem
        suite, load_error = load_file_suite(loader, module_name)
        if load_error is not None:
            suite = unittest.TestSuite([_load_failure(module_name, load_error)])
        started_on_load[name] = guard.attempts()
        file_suites.append(TimedFileSuite(name, suite, file_done))

    def client_starts(name):
        # A process that outlives its test can write its call later: it then counts for the file running by then.
        return started_on_load.pop(name, []) + guard.attempts()

    def make_result(*arguments):
        result = RecordingResult(*arguments)
        result.client_starts = client_starts
        return result

    runner.resultclass = make_result
    result = runner.run(unittest.TestSuite(file_suites))
    payload = {"format": 1, "worker": plan["worker"], "suite": plan["suite"], "folder": plan["folder"],
               "files": file_records, "tests": result.records,
               "totals": {"tests": result.testsRun, **python_outcomes(result.records)},
               "ok": result.wasSuccessful()}
    result_path = Path(plan["result"])
    temporary = result_path.with_suffix(".tmp")
    temporary.write_text(json.dumps(payload, indent=1))
    temporary.replace(result_path)
    protocol.close()
    return 0


class _client_start(unittest.TestCase):
    """Stands for a test file that tried to start a Claude or Codex client."""

    def __init__(self, module_name):
        super().__init__("test_client_start")
        self._module_name = module_name

    def id(self):
        return "%s (client start)" % self._module_name

    def __str__(self):
        return self.id()

    def test_client_start(self):
        raise AssertionError("not run: the runner adds the failure itself")


class _load_failure(unittest.TestCase):
    """One failing test standing for a test file that could not be imported."""

    def __init__(self, module_name, message):
        super().__init__("test_import_failed")
        self._module_name = module_name
        self._message = message

    def id(self):
        return "%s (import)" % self._module_name

    def test_import_failed(self):
        raise AssertionError(self._message)


# --------------------------------------------------------------------------- parent process

class Progress:
    """The live progress: one rewritten line on a terminal, milestone lines in a captured log."""

    def __init__(self, total, label="files"):
        self.total = total
        self.label = label
        self.done = 0
        self.tests = 0
        self.failures = 0
        self.errors = 0
        self.tap_points = 0
        self.started = time.monotonic()
        self.lock = threading.Lock()
        self._terminal = sys.stderr.isatty()
        self._last_line_length = 0
        self._last_percent = -10
        self._drawn = False

    def update(self, done=0, tests=0, failures=0, errors=0, tap_points=0):
        with self.lock:
            self.tap_points += tap_points
            self.done += done
            self.tests += tests
            self.failures += failures
            self.errors += errors
            self._draw()

    def _draw(self, final=False):
        elapsed = int(time.monotonic() - self.started)
        # A worker can send every progress event and still die before saving its result.
        if not final and self.tap_points:
            line = "%d/%d %s, %d TAP results received, %ds" % (
                self.done, self.total, self.label, self.tap_points, elapsed)
        elif not final and (self.done or self.tests):
            line = "unconfirmed: %d file reports, %d tests, %d failed, %d errors, %ds" % (
                self.done, self.tests, self.failures, self.errors, elapsed)
        else:
            line = "%d/%d %s, %d tests, %d failed, %d errors, %ds" % (
                self.done, self.total, self.label, self.tests, self.failures, self.errors, elapsed)
        if not self._terminal:
            # A CI log keeps every line: report every tenth of the files instead of one giant \r line.
            percent = self.done * 100 // self.total if self.total else 100
            if not final and percent < self._last_percent + 10:
                return
            self._last_percent = percent
            sys.stderr.write(line + "\n")
            sys.stderr.flush()
            return
        sys.stderr.write("\r%s%s" % (line, " " * max(0, self._last_line_length - len(line))))
        sys.stderr.flush()
        self._last_line_length = len(line)
        self._drawn = True

    def close(self, merged):
        with self.lock:
            totals = merged["totals"]
            self.done = len(merged["files"])
            self.tests = totals["tests"]
            self.failures = totals["failures"]
            self.errors = totals["errors"]
            self._draw(final=True)
            if self._drawn:
                sys.stderr.write("\n")
                sys.stderr.flush()


class WorkerHandle:
    """One running worker process: its pipe is read for progress while it runs."""

    def __init__(self, name, files, command, run_dir, env, progress):
        self.name = name
        self.files = files
        self.progress = progress
        self.log = open(run_dir / ("worker-%s.log" % name), "w", encoding="utf-8")
        self.process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=self.log,
                                        env=env, cwd=str(REPO_ROOT), encoding="utf-8")
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()

    def _read(self):
        for line in self.process.stdout:
            line = line.strip()
            if line.startswith(PROGRESS_TAG):
                try:
                    event = json.loads(line[len(PROGRESS_TAG):])
                    self.progress.update(done=1, tests=event["tests"], failures=event["failures"],
                                         errors=event["errors"])
                except ValueError:
                    pass
        self.process.stdout.close()

    def harvest(self):
        self.process.wait()
        self.reader.join(timeout=30)
        self.log.close()
        return self.process.returncode


def child_environment(installed, repo_root):
    """The workers' environment.

    With --installed the environment is inherited unchanged: the worker runs with -I, which makes it ignore
    every PYTHON* variable for its own imports, and tests that start host processes hand the environment on
    (CI sets PYTHONPATH to the tests folder for exactly that). Without --installed the PYTHON* variables are
    cleared and PYTHONPATH points at the checkout's source directories (tools/test_env.py).
    """
    env = dict(os.environ)
    if installed:
        return env
    env = {name: value for name, value in env.items() if not name.startswith("PYTHON")}
    env["PYTHONPATH"] = os.pathsep.join(source_paths(repo_root))
    return env


def worker_command(python, cache, plan_path, installed=False):
    arguments = [python, "-I" if installed else "-s"]
    arguments.extend(["-X", "pycache_prefix=%s" % PYCACHE_DIR] if cache else ["-B"])
    arguments.extend([str(Path(__file__).resolve()), "--_worker", str(plan_path)])
    return arguments


def run_suite_files(suite_name, files, jobs, python, cache, installed, run_dir, serial, per_file):
    """Run one python suite's files in worker processes; returns the merged result dictionary."""
    started = time.monotonic()
    groups = ([files] if serial else [[name] for name in files] if per_file
              else plan_shards(files, load_times(), jobs))
    progress = Progress(sum(len(group) for group in groups))
    progress.update()
    env = child_environment(installed, REPO_ROOT)
    results = {}
    exit_codes = {}
    worker_files = {"%s-%d" % (suite_name, index + 1): group for index, group in enumerate(groups)}
    pending = deque(worker_files.items())
    active = []
    concurrency = min(jobs, len(pending))
    try:
        while pending or active:
            while pending and len(active) < concurrency:
                name, group = pending.popleft()
                plan = {"suite": suite_name, "worker": name, "folder": SUITES[suite_name][0],
                        "files": group, "result": str(run_dir / ("result-%s.json" % name))}
                plan_path = run_dir / ("plan-%s.json" % name)
                plan_path.write_text(json.dumps(plan, indent=1))
                active.append(WorkerHandle(name, group,
                                           worker_command(python, cache, plan_path, installed), run_dir, env,
                                           progress))
            finished = [handle for handle in active if handle.process.poll() is not None]
            if not finished:
                time.sleep(0.05)
                continue
            for handle in finished:
                active.remove(handle)
                code = handle.harvest()
                exit_codes[handle.name] = code
                try:
                    results[handle.name] = json.loads(
                        (run_dir / ("result-%s.json" % handle.name)).read_text())
                except (OSError, ValueError):
                    results[handle.name] = None
                if results[handle.name] is None:
                    print("worker %s exited with code %s and left no result file" % (handle.name, code),
                          file=sys.stderr)
    except KeyboardInterrupt:
        for handle in active:
            handle.process.terminate()
        for handle in active:
            try:
                handle.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                handle.process.kill()
        raise
    merged = merge_results(results, worker_files, exit_codes)
    progress.close(merged)
    merged["wall_seconds"] = time.monotonic() - started
    return merged


def run_error(name, detail):
    return {"id": name, "outcome": "error", "seconds": 0.0, "detail": detail}


def minimum_passes(totals):
    """Legacy counts may include fixture errors and skips without corresponding tests."""
    return max(0, totals["tests"] - totals["failures"] - totals["errors"] - totals["skipped"]
               - totals["expected_failures"] - totals["unexpected_successes"])


def worker_timings(result, planned, reported):
    """Use only reported files when the worker status and failure counts agree."""
    # A failed test from a missing file can explain the worker status. It still
    # earns no credit in the merged results or the timing cache.
    keys = {"failed": "failures", "error": "errors", "unexpected_success": "unexpected_successes"}
    failures = Counter((row.get("file"), keys[row["outcome"]])
                       for row in result["tests"] if row["outcome"] in keys)
    failed_files = {name for name, _ in failures}
    if result["ok"] != (not failures) or not failed_files.issubset(planned):
        return {}
    totals = result.get("totals") or {}
    for key in keys.values():
        if totals.get(key, 0) != sum(failures[name, key] for name in failed_files):
            return {}
        if any(record[key] != failures[name, key] for name, record in reported.items()):
            return {}

    # A fixture skip can increase skipped without increasing testsRun. Older records
    # have no per-test file names, so only their file counts can establish work.
    ran = {row.get("file") for row in result["tests"] if row["outcome"] in ("passed", "expected_failure")}
    return {name: record["seconds"] for name, record in reported.items()
            if name not in failed_files and record["seconds"] > 0 and record["tests"] > 0
            and (name in ran or record["tests"] > record["skipped"])}


def merge_results(worker_results, worker_files, exit_codes=None):
    """Merge worker result files; a worker that died becomes errors on its unreported files."""
    files, tests, errors = [], [], []
    timings = {}
    passed = 0
    ok = True
    for name in sorted(worker_files):
        result = worker_results.get(name)
        code = (exit_codes or {}).get(name)
        planned = set(worker_files[name])
        reported = {}
        if result:
            ok = ok and result["ok"]
            reported = {row["file"]: dict(row, seconds=measured_seconds(row.get("seconds")))
                        for row in result["files"] if row["file"] in planned}
            files.extend(reported.values())
            complete = planned == reported.keys()
            rows = [row for row in result["tests"]
                    if row.get("file") in reported or (complete and "file" not in row)]
            tests.extend(rows)
            passed += sum(row["outcome"] == "passed" for row in rows)
            if not complete and not any("file" in row for row in result["tests"]):
                # Older workers have no per-test file names. Only file totals are attributable.
                passed += sum(minimum_passes(row) for row in reported.values())
            if code:
                errors.append(run_error("worker %s" % name, "exited with code %d after writing results" % code))
            else:
                timings.update(worker_timings(result, planned, reported))
        for file_name in worker_files[name]:
            if file_name in reported:
                continue
            message = ("worker %s exited without a result file" % name if result is None
                       else "worker %s left no result for this file" % name)
            if result is None and code is not None:
                message += " (exit code %d)" % code
            errors.append(run_error(file_name, message))
    totals = {key: sum(record[key] for record in files)
              for key in ("tests", "failures", "errors", "skipped", "expected_failures",
                          "unexpected_successes")}
    totals["errors"] += len(errors)
    failures = errors + [record for record in tests
                         if record["outcome"] in ("failed", "error", "unexpected_success")]
    return {"files": files, "tests": tests, "totals": totals, "failures": failures, "timings": timings,
            "passed": passed, "ok": ok and not failures}


# --------------------------------------------------------------------------- dashboard suite

def _unquote(text):
    if text and text[0] == text[-1] and text[0] in "'\"":
        text = text[1:-1].replace("\\n", "\n")
    return text.splitlines()[0] if text else ""


class _TapScope:
    """Immediate results at one level of Node's TAP output."""

    def __init__(self, indent):
        self.indent = indent
        self.points = 0
        self.failed = False
        self.planned = False


class TapReader:
    """Reads node --test's TAP stream: failing tests with their first error line, and totals."""

    counts = ("tests", "pass", "fail", "cancelled", "skipped", "todo")
    cancellation_types = ("cancelledByParent", "testTimeoutFailure", "testAborted")

    def __init__(self, progress):
        self.progress = progress
        self.failures = []
        self.nested_failures = []
        self.browser_skips = []
        self.totals = {}
        self._observed = Counter()
        self._top_level = _TapScope(0)
        self._scopes = [self._top_level]
        self._failed_child = False
        self._file_number = False
        self._invalid = None
        self._outcome = None
        self._yaml_indent = None
        self._failure = None
        self._in_stack = False

    def _point(self, raw, body, indent):
        # Node prints children and their plan four spaces deeper than the
        # following parent point. The first point can be several levels deep.
        scope = self._scopes[-1]
        self._failed_child = False
        if self._file_number:
            self._invalid = "out-of-order TAP results"
        if indent < scope.indent:
            if not scope.planned or scope.indent != indent + 4:
                self._invalid = "missing nested TAP plan or parent result"
            self._failed_child = self._scopes.pop().failed
            scope = self._scopes[-1]
        if scope.planned:
            self._invalid = "result after TAP plan"
        if indent > scope.indent:
            scope = _TapScope(indent)
            self._scopes.append(scope)
        scope.points += 1
        number = re.match(r"(?:not ok|ok) ([0-9]+)(?: |$)", body)
        if not number or number[1] != str(scope.points):
            # Node numbers a file that reached --test-timeout by its place among the files. Its failure type confirms it.
            self._file_number = bool(number) and not indent and re.match(r"not ok [0-9]+ - .*\.test\.js$", body) is not None
            if not self._file_number:
                self._invalid = "out-of-order TAP results"
        directive = re.search(r" # (SKIP|TODO)(?: |$)", body, re.IGNORECASE)
        if directive:
            self._outcome = "todo" if directive[1].lower() == "todo" else "skipped"
        else:
            self._outcome = "fail" if body.startswith("not ok") else "pass"
        self._observed[self._outcome] += 1
        if self._outcome == "skipped":
            reason = body[directive.end():].strip()
            if not reason or BROWSER_SKIP.search(reason):
                name = re.sub(r"^ok \d+ - ", "", body[:directive.start()])
                self.browser_skips.append("%s — %s" % (name, reason or "no reason given"))
        self._failure = None
        self._in_stack = False
        if self._outcome == "fail":
            scope.failed = True
            name = re.sub(r"^\d+ - ", "", body[6:].strip())
            self._failure = {"id": name, "outcome": "failed", "seconds": 0.0,
                             "detail": None, "raw": raw}
            (self.nested_failures if indent else self.failures).append(self._failure)
        self.progress.update(tap_points=1)

    def _diagnostic(self, body, indent):
        if indent == self._yaml_indent:
            key, _, value = body.partition(":")
            if body == "...":
                self._yaml_indent = None
                if (self._failure and self._failure.get("suite")
                        and self._failure.get("type") == "subtestsFailed" and not self._failed_child):
                    self._invalid = "failed suite without a failed child"
            elif key == "type" and _unquote(value.strip()) == "suite" and self._outcome:
                # Node includes nested tests in the counts, but excludes describe wrappers.
                self._observed[self._outcome] -= 1
                self._observed["suites"] += 1
                self._outcome = None
                if self._failure:
                    self._failure["suite"] = True
            elif key == "failureType" and self._failure:
                self._failure["type"] = _unquote(value.strip())
                if self._failure["type"] == "testTimeoutFailure":
                    self._file_number = False
                if self._failure["type"] in self.cancellation_types:
                    self._failure["outcome"] = "error"
        if self._failure is not None:
            if body.startswith("error:") and self._failure["detail"] is None:
                value = body.split(":", 1)[1].strip()
                if value in ("|", "|-", "|+", ">", ">-", ">+"):
                    self._in_stack = True
                else:
                    self._failure["detail"] = _unquote(value)
                    self._in_stack = False
            elif body.startswith("stack: |"):
                self._in_stack = True
            elif self._in_stack and body and self._failure["detail"] is None:
                self._failure["detail"] = body
                self._in_stack = False

    def feed(self, line):
        raw = line.rstrip("\r\n")
        body = raw.strip()
        indent = len(raw) - len(raw.lstrip())
        if self._yaml_indent is not None:
            # Multiline errors may contain literal points, plans or bailouts.
            self._diagnostic(body, indent)
            return
        if raw.startswith("# "):
            # Console output can look exactly like the final counts.
            if not self._top_level.planned:
                return
            field, _, value = raw[2:].partition(" ")
            if field in self.counts or field == "suites":
                try:
                    if field in self.totals or not re.fullmatch(r"[0-9]+", value):
                        raise ValueError
                    self.totals[field] = int(value)
                except ValueError:
                    self._invalid = "invalid or duplicate %s count" % field
                return
            if field == "duration_ms":
                return
        if self._top_level.planned and body:
            self._invalid = "unexpected output after TAP plan"
        if body.startswith("Bail out!"):
            self._invalid = body
        elif re.match(r"[+-]?[0-9]+\s*\.\.", body):
            scope = self._scopes[-1]
            if scope.planned or scope.indent != indent or raw[indent:] != "1..%d" % scope.points:
                self._invalid = "plan disagrees with TAP results"
            scope.planned = True
        elif body == "---" and indent:
            self._yaml_indent = indent
        elif re.match(r"^(?:not ok|ok)(?: |$)", body):
            self._point(raw, body, indent)
        elif self._failure:
            self._diagnostic(body, indent)

    def problem(self):
        """Only a complete terminal report earns credit. Each plan counts its immediate points."""
        if self._invalid or self._file_number:
            return self._invalid or "out-of-order TAP results"
        if not self._top_level.planned:
            return "missing top-level TAP plan"
        missing = [key for key in self.counts if key not in self.totals]
        if missing:
            return "missing %s" % ", ".join(missing)
        totals = self.totals
        if not totals["tests"] or not self._top_level.points:
            return "no tests reported"
        if self._yaml_indent is not None:
            return "unterminated TAP diagnostics"
        if totals["tests"] != sum(totals[key] for key in self.counts[1:]):
            return "inconsistent test totals"
        if (any(totals[key] != self._observed[key] for key in ("pass", "skipped", "todo"))
                or totals["fail"] + totals["cancelled"] != self._observed["fail"]
                or ("suites" in totals and totals["suites"] != self._observed["suites"])):
            return "totals disagree with TAP results"
        known = Counter(record["outcome"] for record in self.failures + self.nested_failures
                        if not record.get("suite") and "type" in record)
        if known["error"] > totals["cancelled"] or known["failed"] > totals["fail"]:
            return "failure details disagree with cancellation counts"
        return None


def node_error(group, code, log_path, problem, observed):
    message = "node --test exited with status %d" % code
    if problem:
        message = "incomplete TAP (%s), %s" % (problem, message)
    if not observed:
        output = log_path.read_text(encoding="utf-8", errors="replace")
        lines = [line.strip() for line in output.splitlines() if line.strip()]
        detail = next((line for line in lines if "error" in line.lower() or "exception" in line.lower()),
                      lines[0] if lines else "")
        if detail:
            message += ": " + detail
    return run_error(", ".join(group), message)


def browser_problems():
    """One line for each browser tool of the dashboard tests that is missing or broken."""
    problems = []
    node = shutil.which("node")
    if node is None:
        raise RunnerError("node is not on PATH; the dashboard suite needs it")
    try:
        check = subprocess.run([node, "-e", PLAYWRIGHT_CHECK], cwd=str(REPO_ROOT / SUITES["dashboard"][0]),
                               capture_output=True, encoding="utf-8", errors="replace", timeout=60)
        if check.returncode:
            detail = next((line.strip() for line in check.stderr.splitlines() if re.match(r"\w*Error\b", line)),
                          "node exited with status %d" % check.returncode)
            problems.append("Playwright with Chromium is missing or broken: %s" % detail)
    except (OSError, subprocess.TimeoutExpired) as error:
        problems.append("Playwright with Chromium is missing or broken: %s" % error)
    for command in CHROME_COMMANDS:
        try:
            if subprocess.run([command, "--version"], capture_output=True, timeout=60).returncode == 0:
                break
        except (OSError, subprocess.TimeoutExpired):
            pass
    else:
        problems.append("command-line Chrome is missing or broken: none of %s answers --version"
                        % ", ".join(CHROME_COMMANDS))
    return problems


def run_dashboard_files(files, jobs, run_dir, serial, per_file):
    """Run the dashboard suite with node --test; failures and totals come from the TAP stream."""
    node = shutil.which("node")
    if node is None:
        raise RunnerError("node is not on PATH; the dashboard suite needs it")
    if per_file:
        groups = [[name] for name in files]
    else:
        groups = [sorted(files)] if files else []
    completed, errors, failures, unconfirmed, browser_skips = [], [], [], [], []
    totals = Counter()
    started = time.monotonic()
    progress = Progress(len(files), "files" if len(files) > 1 else "file")
    progress.update()
    for index, group in enumerate(groups):
        reader = TapReader(progress)
        command = [node, "--test", "--test-reporter=tap",
                   "--test-concurrency=%d" % (1 if serial or per_file else jobs)]
        # The time limit fails a test but leaves its timers running, and they would keep its file open for good.
        command += ["--test-timeout=%d" % (DASHBOARD_FILE_SECONDS * 1000), "--test-force-exit"]
        command.extend(str(REPO_ROOT / name) for name in group)
        log_path = run_dir / ("worker-dashboard-%d.log" % (index + 1))
        invalid_utf8 = False
        with open(log_path, "wb", buffering=0) as log, subprocess.Popen(
                command, stdout=subprocess.PIPE, stderr=log, cwd=str(REPO_ROOT)) as process:
            # Binary lines keep split writes together and preserve the original bytes on abort.
            for data in process.stdout:
                log.write(data)
                try:
                    line = data.decode("utf-8")
                except UnicodeDecodeError:
                    invalid_utf8 = True
                    line = data.decode("utf-8", errors="backslashreplace")
                reader.feed(line)
            code = process.wait()
        if invalid_utf8:
            raw_path = log_path.with_suffix(".raw")
            log_path.replace(raw_path)
            with raw_path.open("rb") as raw, log_path.open("w", encoding="utf-8", newline="") as log:
                for data in raw:
                    log.write(data.decode("utf-8", errors="backslashreplace"))
        browser_skips.extend(reader.browser_skips)
        observed = reader.failures + reader.nested_failures
        problem = "invalid UTF-8" if invalid_utf8 else reader.problem()
        if problem:
            unconfirmed.extend(observed)
            errors.append(node_error(group, code, log_path, problem, observed))
            continue

        totals.update(reader.totals)
        completed.extend({"file": name, "seconds": 0.0} for name in group)
        before = len(errors) + len(failures)
        for record in observed:
            if record.get("suite"):
                # A suite may simply repeat its children's failures, or fail in its own hook.
                if record.get("type") != "subtestsFailed":
                    detail = "%s (node --test status %d)" % (record["detail"] or "suite failed", code)
                    errors.append(run_error(record["id"], detail))
            elif record["outcome"] == "error" or not reader.totals["fail"]:
                failures.append(run_error(record["id"], "cancelled: %s" % (record["detail"] or "no detail")))
            else:
                failures.append(record)
        if code and len(errors) + len(failures) == before:
            errors.append(node_error(group, code, log_path, None, observed))
        progress.update(done=len(group))
    merged = {"files": completed, "passed": totals["pass"], "cancelled": totals["cancelled"],
              "totals": {"tests": totals["tests"], "failures": totals["fail"],
                         "errors": len(errors) + totals["cancelled"], "skipped": totals["skipped"],
                         "expected_failures": totals["todo"], "unexpected_successes": 0},
              "failures": errors + failures, "unconfirmed": unconfirmed, "browser_skips": browser_skips,
              "ok": not errors and not failures, "wall_seconds": time.monotonic() - started}
    progress.close(merged)
    return merged


# --------------------------------------------------------------------------- summary

def format_seconds(seconds):
    seconds = int(seconds)
    if seconds < 60:
        return "%ds" % seconds
    if seconds < 3600:
        return "%dm%02ds" % (seconds // 60, seconds % 60)
    return "%dh%02dm" % (seconds // 3600, (seconds % 3600) // 60)


def format_summary(suite_name, merged, wall, jobs, interpreter, run_dir, slowest_tests=()):
    totals = merged["totals"]
    passed = merged.get("passed")
    if passed is None:
        passed = minimum_passes(totals)
    lines = ["suite %s: %d files, %d tests" % (suite_name, len(merged["files"]), totals["tests"]),
             "  passed %d, failed %d, errors %d, skipped %d, expected failures %d, unexpected successes %d"
             % (passed, totals["failures"], totals["errors"], totals["skipped"],
                totals["expected_failures"], totals["unexpected_successes"]),
             "  wall %s, %d %s, %s" % (format_seconds(wall), jobs, "job" if jobs == 1 else "jobs", interpreter)]
    failures = merged["failures"]
    if "browser_skips" in merged:
        lines.append("  skipped for lack of a browser: %d" % len(merged["browser_skips"]))
    if "browser_problems" in merged:
        problems = list(merged["browser_problems"])
        if merged["browser_skips"]:
            problems.append("%d cases were skipped for lack of a browser:" % len(merged["browser_skips"]))
            problems.extend("  " + skip for skip in merged["browser_skips"][:MAX_PRINTED_FAILURES])
        if problems:
            lines.append("browser requirement NOT met:")
            lines.extend("  " + problem for problem in problems)
        else:
            lines.append("browser requirement met: Playwright and Chrome found, no case skipped for lack of a browser")
    if merged.get("cancelled"):
        lines.append("  cancelled %d (included in errors)" % merged["cancelled"])
    if merged.get("unconfirmed"):
        lines.append("unconfirmed failures from incomplete TAP:")
        for record in merged["unconfirmed"][:MAX_PRINTED_FAILURES]:
            lines.append("  %s — %s" % (record["raw"], record.get("detail") or "no detail"))
    if failures:
        lines.append("failures (%d):" % len(failures))
        for record in failures[:MAX_PRINTED_FAILURES]:
            lines.append("  %s — %s" % (record["id"], record.get("detail") or "no detail"))
        if len(failures) > MAX_PRINTED_FAILURES:
            lines.append("  ... and %d more" % (len(failures) - MAX_PRINTED_FAILURES))
    elif not merged.get("ok", True):
        lines.append("worker reported failure without a failing test record")
    else:
        lines.append("no failures")
    slowest_files = sorted(merged["files"], key=lambda record: -record["seconds"])[:15]
    if slowest_files and slowest_files[0]["seconds"] > 0:
        lines.append("slowest files:")
        lines.extend("  %7.2fs %s" % (record["seconds"], record["file"]) for record in slowest_files)
    if slowest_tests:
        lines.append("slowest tests:")
        lines.extend("  %7.2fs %s" % (record["seconds"], record["id"])
                     for record in sorted(slowest_tests, key=lambda record: -record["seconds"])[:30])
    lines.append("run directory: %s" % run_dir)
    return "\n".join(lines)


# --------------------------------------------------------------------------- entry points

def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="Run the Qorqut test suites in a few long-lived worker processes.")
    parser.add_argument("--suite", choices=SUITE_ORDER + ("all",), default="app",
                        help="which suite to run (default: app)")
    parser.add_argument("--jobs", type=int, default=None,
                        help="worker processes (default: max(1, min(6, cpu_count - 2)))")
    parser.add_argument("--changed", nargs="?", const="origin/dev", default=None, metavar="BASE",
                        help="run only the test files affected by the change (BASE defaults to origin/dev)")
    parser.add_argument("--list", action="store_true",
                        help="print the selection with reasons and exit")
    parser.add_argument("-k", dest="patterns", action="append", default=[], metavar="PATTERN",
                        help="keep only files whose name matches PATTERN (repeatable)")
    parser.add_argument("--serial", action="store_true", help="one process for the whole suite")
    parser.add_argument("--per-file", dest="per_file", action="store_true",
                        help="one process per file")
    parser.add_argument("--no-cache", action="store_true", help="children run with -B (no bytecode)")
    parser.add_argument("--python", default=None, help="interpreter for the workers")
    parser.add_argument("--installed", action="store_true",
                        help="the packages are installed in the interpreter's environment: workers run with -I "
                             "and get no checkout PYTHONPATH")
    parser.add_argument("--require-browser", action="store_true",
                        help="fail the dashboard suite when a browser tool is missing or a browser case was skipped")
    parser.add_argument("--local", action="store_true",
                        help="run on this machine even when ~/.config/qorqut-tests/remote.json names a test machine")
    parser.add_argument("--_worker", default=None, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.serial and args.per_file:
        parser.error("--serial and --per-file are mutually exclusive")
    if args.require_browser and args.suite not in ("dashboard", "all"):
        parser.error("--require-browser needs --suite dashboard or all")
    if args.jobs is not None and args.jobs < 1:
        parser.error("--jobs must be at least 1")
    if args.jobs is None:
        args.jobs = default_jobs()
    return args


def resolve_python(args):
    if args.python:
        return args.python
    if os.environ.get("QORQUT_TEST_PYTHON"):
        return os.environ["QORQUT_TEST_PYTHON"]
    python = _test_env.venv_python(_test_env.default_venv())
    if python.is_file():
        return str(python)
    return sys.executable


def list_selection(selection, suites, base):
    where = " (changed against %s)" % base if base else ""
    print("selected %d file%s for suite%s %s%s:" % (
        len(selection), "" if len(selection) == 1 else "s",
        "" if len(suites) == 1 else "s", " ".join(suites), where))
    for name, reason in selection.items():
        print("  %s — %s" % (name, reason or "suite"))
    if not selection:
        print("  (nothing)")
    return 0


def main(argv=None):
    args = parse_args(argv)
    if args._worker is not None:
        return run_worker(args._worker)
    if not args.local:
        import remote_tests      # a configured test machine runs the suite instead of this one (remote_tests.py)
        code = remote_tests.run(list(sys.argv[1:] if argv is None else argv), REPO_ROOT)
        if code is not None:
            return code
    try:
        return _run(args)
    except KeyboardInterrupt:
        print("run_tests: interrupted", file=sys.stderr)
        return 130
    except RunnerError as error:
        print("run_tests: %s" % error, file=sys.stderr)
        return 2


def _run(args):
    suite_names = list(SUITE_ORDER) if args.suite == "all" else [args.suite]
    if args.changed:
        selection = select_for_changed(git_changed_paths(args.changed), REPO_ROOT, suite_names)
    else:
        selection = {}
        empty = []
        for name in suite_names:
            folder = SUITES[name][0]
            whole = not args.patterns and not args.list
            files = [] if whole and not (REPO_ROOT / folder).is_dir() else suite_files(name, REPO_ROOT)
            if whole and not files:
                empty.append("run_tests: suite %s has no test file in %s" % (name, folder))
            selection.update(dict.fromkeys(files))
        if empty:
            print("\n".join(empty), file=sys.stderr)
            return 1
    selection = dict(sorted(keep_matching(selection, args.patterns).items()))
    if args.list:
        return list_selection(selection, suite_names, args.changed)
    failed = 0
    if args.require_browser and not any(name.startswith(SUITES["dashboard"][0] + "/") for name in selection):
        print("run_tests: browser requirement NOT met: no dashboard test file selected", file=sys.stderr)
        failed = 1
    if not selection:
        print("no test files selected; nothing to run")
        return failed

    run_dir = RUNS_DIR / (time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + "-%d" % os.getpid())
    run_dir.mkdir(parents=True, exist_ok=True)
    python = resolve_python(args)
    cache = not args.no_cache
    if cache:
        PYCACHE_DIR.mkdir(parents=True, exist_ok=True)

    times = load_times()
    summaries = []
    for suite_name in suite_names:
        files = [name for name in selection if name.startswith(SUITES[suite_name][0] + "/")]
        if not files:
            continue
        if SUITES[suite_name][1] == "node":
            problems = browser_problems() if args.require_browser else None
            merged = run_dashboard_files(files, args.jobs, run_dir, args.serial, args.per_file)
            if problems is not None:
                merged["browser_problems"] = problems
                if problems or merged["browser_skips"]:
                    failed = 1
            slowest = ()
        else:
            merged = run_suite_files(suite_name, files, args.jobs, python, cache, args.installed,
                                     run_dir, args.serial, args.per_file)
            slowest = merged["tests"]
            times.update(merged["timings"])
            save_times(times)
        wall = merged.get("wall_seconds", sum(record["seconds"] for record in merged["files"]))
        interpreter = ("node --test" if SUITES[suite_name][1] == "node"
                       else "python %s" % python)
        shown_jobs = 1 if args.serial else args.jobs
        summary = format_summary(suite_name, merged, wall, shown_jobs, interpreter, run_dir, slowest)
        print(summary)
        summaries.append(summary)
        if (not merged.get("ok", True) or merged["totals"]["failures"] or merged["totals"]["errors"]
                or merged["totals"]["unexpected_successes"]):
            failed = 1
    (run_dir / "summary.txt").write_text("\n\n".join(summaries) + "\n", encoding="utf-8")
    (run_dir / "run.json").write_text(json.dumps(
        {"format": 1, "suite": args.suite, "base": args.changed, "python": python, "jobs": args.jobs,
         "installed": args.installed, "selection": selection}, indent=1))
    return failed


if __name__ == "__main__":
    # The CLI emits summaries on stdout and workers send test output to stderr.
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8", errors="backslashreplace")
    sys.exit(main())
