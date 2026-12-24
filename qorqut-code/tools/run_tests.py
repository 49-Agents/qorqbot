#!/usr/bin/env python3
"""Run the Qorqut test suites in a few long-lived worker processes.

The suite is split into test FILES, and the files are assigned to a small number of worker
processes, balanced by the timing cache in ``~/.cache/qorqut-tests/times.json`` (slowest file
first, greedy to the least loaded worker), so the imports, the catalog and the schema caches a
process builds stay warm for all the files it runs. One worker loads its files with unittest's
own loader with the suite folder as the top-level directory (imports work exactly as with
``unittest discover``) and runs them in one ``TextTestRunner``.

    python3 qorqut-code/tools/run_tests.py [--suite app|system|tools|distribution|context|ci|dashboard|all]
        [--jobs N] [--changed [BASE]] [--list] [-k PATTERN] [--serial] [--per-file] [--no-cache] [--python PATH]
        [--installed]

Options:
  --suite     Which suite to run (default: app). ``all`` runs every suite in turn.
  --jobs N    Worker processes to run in parallel (default: max(1, min(6, cpu_count - 2))).
  --changed   Only the test files affected by the change under test: ``git diff --name-only
              BASE...HEAD`` plus uncommitted (staged, unstaged and untracked) changes. BASE
              defaults to ``origin/dev`` and may be given as ``--changed BASE``. A changed test
              file selects itself; a changed first-party module (qorqut, qorqut_operations,
              qorqut_context, qorqut_agentic, qorqut_system, qorqut_docs_versioning and the
              built-in extension packages, or a helper module of a suite folder) selects the test
              files whose static import closure reaches it; other changes map by a small table
              (``qorqut-code/dashboard/**`` to the dashboard Node tests, ``qorqut-agentic
              .../resources/defaults/**`` to test files with skill/role/catalog/agentic in their
              name, docs-only and CI configuration to nothing, this runner itself to its own unit
              tests, another suite's test file to nothing for the suites not being run), and any
              change the table does not know selects every file of the suite, because an
              unclassified change must get coverage, not silently skip it (tools/ci/changes.py
              follows the same rule).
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

Each worker writes a machine-readable result file (per test: id, outcome, seconds; per file:
seconds) into the run directory under ``~/.cache/qorqut-tests/runs/<UTC timestamp>/``; the parent
merges them, records per-file seconds back into times.json and prints a summary with the totals,
the wall time, every failure with its first error line and the slowest files and tests. Exit
status: 1 when any test failed or errored, 2 on a usage or environment error, else 0.

The dashboard suite runs ``node --test --test-concurrency=<jobs>`` on
qorqut-code/dashboard/tests/*.test.js (or the selection) and reports its failures from the TAP
stream. The test caches (QORQUT_TEST_NO_TEMPLATE, QORQUT_TEST_NO_DB_TEMPLATE,
QORQUT_DISABLE_LOAD_CACHE) and every other environment variable are passed to the workers
unchanged; only the source mode replaces the PYTHON* variables (see --installed above).
"""
from __future__ import annotations

import argparse
import ast
from collections import deque
import fnmatch
import json
import os
from pathlib import Path
import re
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
RUNS_DIR = CACHE_HOME / "runs"
PYCACHE_DIR = CACHE_HOME / "pycache"
VENV_PYTHON = CACHE_HOME / "venv" / "bin" / "python"

SUITES = {  # suite name -> (test folder relative to the repository root, kind)
    "app": ("qorqut-code/app/tests", "python"),
    "system": ("qorqut-system/tests", "python"),
    "tools": ("qorqut-code/tools/tests", "python"),
    "distribution": ("qorqut-code/tools/distribution/tests", "python"),
    "context": ("qorqut-code/qorqut-context/tests", "python"),
    "ci": ("qorqut-code/tools/ci/tests", "python"),
    "dashboard": ("qorqut-code/dashboard/tests", "node"),
}
SUITE_ORDER = ("app", "system", "tools", "distribution", "context", "ci", "dashboard")
TEST_PATTERN = "test*.py"      # unittest discover's default pattern
NODE_PATTERN = "*.test.js"
AGENTIC_DEFAULTS = "qorqut-agentic/src/qorqut_agentic/resources/defaults/"
AGENTIC_NAME_WORDS = ("skill", "role", "catalog", "agentic")
PROGRESS_TAG = "@file "
MAX_PRINTED_FAILURES = 50

TOOLS_DIR = Path(__file__).resolve().parent
RUNNER_FILE = Path(__file__).resolve().relative_to(REPO_ROOT).as_posix()


def _load_source_paths():
    """``source_paths`` from tools/test_env.py.

    The tools folder goes on sys.path only for this import: workers started with ``-I`` (--installed) do not
    have their script directory there, and the runner's unit tests import this file from another folder.
    """
    added = str(TOOLS_DIR) not in sys.path
    if added:
        sys.path.insert(0, str(TOOLS_DIR))
    try:
        from test_env import source_paths as imported
    finally:
        if added:
            sys.path.remove(str(TOOLS_DIR))
    return imported


_test_env_source_paths = _load_source_paths()


class RunnerError(Exception):
    """A usage or environment problem the caller can fix."""


# --------------------------------------------------------------------------- shared helpers

def source_paths(repo_root):
    """The checkout's first-party source directories, in import order (tools/test_env.py)."""
    return [str(Path(path)) for path in _test_env_source_paths(repo_root)]


def default_jobs():
    return max(1, min(6, (os.cpu_count() or 2) - 2))


def load_times():
    try:
        data = json.loads(TIMES_PATH.read_text())
        if isinstance(data, dict) and isinstance(data.get("files"), dict):
            return {name: float(seconds) for name, seconds in data["files"].items()}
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
    parses what changed.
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
        cached = self._load_cache() if use_cache else {}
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
    def _load_cache():
        try:
            data = json.loads(IMPORTS_PATH.read_text())
            if isinstance(data, dict) and isinstance(data.get("files"), dict):
                return data["files"]
        except (OSError, ValueError):
            pass
        return {}

    @staticmethod
    def _save_cache(files):
        try:
            CACHE_HOME.mkdir(parents=True, exist_ok=True)
            temporary = IMPORTS_PATH.with_suffix(".tmp")
            temporary.write_text(json.dumps({"format": 1, "files": files}, sort_keys=True))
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


def is_document(path):
    """Markdown files and files inside a docs/ folder are documentation, not build input."""
    return path.endswith(".md") or "/docs/" in path or path.startswith("docs/")


def all_suite_files(repo_root):
    """Every test file of every suite, to tell another suite's file from an unrelated change."""
    files = set()
    for name in SUITE_ORDER:
        try:
            files.update(suite_files(name, repo_root))
        except RunnerError:
            continue
    return files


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

def plan_shards(files, times, jobs):
    """Spread files over jobs workers: cached seconds, longest first, greedy to the least loaded.

    Files without a cached time get the median of the known times of the selection (or of the
    whole cache, or 0 when nothing is known). Each worker's files stay in alphabetical order,
    the order ``unittest discover`` uses.
    """
    if not files:
        return []
    jobs = max(1, min(jobs, len(files)))
    known = [times[name] for name in files if name in times]
    if not known and times:
        known = list(times.values())
    median = statistics.median(known) if known else 0.0
    estimate = {name: times.get(name, median) for name in files}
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

    @staticmethod
    def first_line(exc_type, exc_value):
        text = "".join(traceback.format_exception_only(exc_type, exc_value)).strip()
        return text.splitlines()[0] if text else (exc_type.__name__ if exc_type else "error")

    def startTest(self, test):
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
            self._current["outcome"] = outcome
            if err is not None:
                self._current["detail"] = self.first_line(err[0], err[1])
        else:
            # Class and module level errors never pass through startTest/stopTest.
            identifier = test.id() if hasattr(test, "id") else str(test)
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
            self._current["outcome"] = outcome
            self._current["detail"] = self.first_line(err[0], err[1])


def worker_streams():
    """Keep a private line for the progress protocol; tests print to stderr, the worker log."""
    protocol_fd = os.dup(1)
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    return os.fdopen(protocol_fd, "w", buffering=1)


def load_file_suite(loader, module_name):
    """One file's tests with a load error message, or (suite, None) when the file imports."""
    try:
        return loader.loadTestsFromName(module_name), None
    except Exception as error:      # a file that fails to load must not take the worker down
        message = RecordingResult.first_line(type(error), error)
        return unittest.TestSuite(), message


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
        before_records = len(result.records)
        try:
            return super().run(result, debug)
        finally:
            outcomes = [record["outcome"] for record in result.records[before_records:]]
            self.record = {
                "file": self.filename,
                "seconds": round(time.monotonic() - started, 3),
                "tests": result.testsRun - before_tests,
                "failures": outcomes.count("failed"),
                "errors": outcomes.count("error"),
                "skipped": outcomes.count("skipped"),
                "expected_failures": outcomes.count("expected_failure"),
                "unexpected_successes": outcomes.count("unexpected_success"),
            }
            self.on_complete(self.record)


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

    loader = unittest.TestLoader()
    runner = unittest.TextTestRunner(stream=sys.stderr, verbosity=1, resultclass=RecordingResult)
    file_records = []

    def file_done(record):
        file_records.append(record)
        protocol.write("%s%s\n" % (PROGRESS_TAG, json.dumps(record)))

    file_suites = []
    for name in plan["files"]:
        module_name = Path(name).stem
        suite, load_error = load_file_suite(loader, module_name)
        if load_error is not None:
            suite = unittest.TestSuite([_load_failure(module_name, load_error)])
        file_suites.append(TimedFileSuite(name, suite, file_done))
    result = runner.run(unittest.TestSuite(file_suites))
    totals = {key: sum(record[key] for record in file_records)
              for key in ("tests", "failures", "errors", "skipped", "expected_failures",
                          "unexpected_successes")}
    payload = {"format": 1, "worker": plan["worker"], "suite": plan["suite"], "folder": plan["folder"],
               "files": file_records, "tests": result.records, "totals": totals,
               "ok": totals["failures"] == 0 and totals["errors"] == 0
                     and totals["unexpected_successes"] == 0}
    result_path = Path(plan["result"])
    temporary = result_path.with_suffix(".tmp")
    temporary.write_text(json.dumps(payload, indent=1))
    temporary.replace(result_path)
    protocol.close()
    return 0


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
        self.started = time.monotonic()
        self.lock = threading.Lock()
        self._terminal = sys.stderr.isatty()
        self._last_line_length = 0
        self._last_percent = -10
        self._drawn = False

    def update(self, done=0, tests=0, failures=0, errors=0):
        with self.lock:
            self.done += done
            self.tests += tests
            self.failures += failures
            self.errors += errors
            self._draw()

    def _draw(self):
        elapsed = int(time.monotonic() - self.started)
        line = "%d/%d %s, %d tests, %d failed, %d errors, %ds" % (
            self.done, self.total, self.label, self.tests, self.failures, self.errors, elapsed)
        if not self._terminal:
            # A CI log keeps every line: report every tenth of the files instead of one giant \r line.
            percent = self.done * 100 // self.total if self.total else 100
            if self.done < self.total and percent < self._last_percent + 10:
                return
            self._last_percent = percent
            sys.stderr.write(line + "\n")
            sys.stderr.flush()
            return
        sys.stderr.write("\r%s%s" % (line, " " * max(0, self._last_line_length - len(line))))
        sys.stderr.flush()
        self._last_line_length = len(line)
        self._drawn = True

    def close(self):
        with self.lock:
            if self._drawn:
                sys.stderr.write("\n")
                sys.stderr.flush()


class WorkerHandle:
    """One running worker process: its pipe is read for progress while it runs."""

    def __init__(self, name, files, command, run_dir, env, progress):
        self.name = name
        self.files = files
        self.progress = progress
        self.log = open(run_dir / ("worker-%s.log" % name), "w")
        self.process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=self.log,
                                        env=env, cwd=str(REPO_ROOT), text=True)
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
    progress.close()
    merged = merge_results(results, worker_files)
    merged["wall_seconds"] = time.monotonic() - started
    return merged


def merge_results(worker_results, worker_files):
    """Merge worker result files; a worker that died becomes errors on its unreported files."""
    files, tests = [], []
    for name in sorted(worker_files):
        result = worker_results.get(name)
        reported = {record["file"]: record for record in result["files"]} if result else {}
        if result:
            files.extend(result["files"])
            tests.extend(result["tests"])
        for file_name in worker_files[name]:
            if file_name in reported:
                continue
            message = ("worker %s exited without a result file" % name if result is None
                       else "worker %s left no result for this file" % name)
            files.append({"file": file_name, "seconds": 0.0, "tests": 1, "failures": 0, "errors": 1,
                          "skipped": 0, "expected_failures": 0, "unexpected_successes": 0})
            tests.append({"id": file_name, "outcome": "error", "seconds": 0.0, "detail": message})
    totals = {key: sum(record[key] for record in files)
              for key in ("tests", "failures", "errors", "skipped", "expected_failures",
                          "unexpected_successes")}
    failures = [record for record in tests
                if record["outcome"] in ("failed", "error", "unexpected_success")]
    return {"files": files, "tests": tests, "totals": totals, "failures": failures}


# --------------------------------------------------------------------------- dashboard suite

def _unquote(text):
    if text and text[0] == text[-1] and text[0] in "'\"":
        text = text[1:-1].replace("\\n", "\n")
    return text.splitlines()[0] if text else ""


class TapReader:
    """Reads node --test's TAP stream: failing tests with their first error line, and totals."""

    def __init__(self, progress):
        self.progress = progress
        self.failures = []
        self.totals = {}
        self._failure = None
        self._in_stack = False

    def feed(self, line):
        stripped = line.rstrip("\n")
        top_level = not stripped[:1].isspace()
        if top_level and stripped.startswith("not ok"):
            name = stripped[6:].strip()
            name = name.split(" ", 2)[-1] if re.match(r"^\d+ - ", name) else name
            self._failure = {"id": name, "outcome": "failed", "seconds": 0.0, "detail": None}
            self.failures.append(self._failure)
            self._in_stack = False
            self.progress.update(tests=1, failures=1)
        elif top_level and stripped.startswith("ok"):
            self._failure = None
            self._in_stack = False
            self.progress.update(tests=1)
        elif stripped.startswith("# "):
            field, _, value = stripped[2:].partition(" ")
            if field in ("tests", "pass", "fail", "skipped", "todo", "cancelled"):
                try:
                    self.totals[field] = int(value)
                except ValueError:
                    pass
        elif self._failure is not None:
            body = stripped.strip()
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


def run_dashboard_files(files, jobs, run_dir, serial, per_file):
    """Run the dashboard suite with node --test; failures and totals come from the TAP stream."""
    node = shutil.which("node")
    if node is None:
        raise RunnerError("node is not on PATH; the dashboard suite needs it")
    if per_file:
        groups = [[name] for name in files]
    else:
        groups = [sorted(files)] if files else []
    results, failures = [], []
    started = time.monotonic()
    for index, group in enumerate(groups):
        progress = Progress(len(group), "files" if len(group) > 1 else "file")
        progress.update()
        reader = TapReader(progress)
        command = [node, "--test", "--test-reporter=tap",
                   "--test-concurrency=%d" % (1 if serial or per_file else jobs)]
        command.extend(str(REPO_ROOT / name) for name in group)
        log = open(run_dir / ("worker-dashboard-%d.log" % (index + 1)), "w")
        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=log,
                                   cwd=str(REPO_ROOT), text=True)
        for line in process.stdout:
            log.write(line)
            reader.feed(line)
        process.stdout.close()
        code = process.wait()
        log.close()
        if code != 0 and not reader.failures:
            output = (run_dir / ("worker-dashboard-%d.log" % (index + 1))).read_text(errors="replace")
            lines = [line.strip() for line in output.splitlines() if line.strip()]
            detail = next((line for line in lines
                           if "error" in line.lower() or "exception" in line.lower()
                           or line.startswith("not ok")), None)
            detail = detail or "node --test exited with status %d%s" % (
                code, ": " + lines[0] if lines else "")
            reader.failures.append({"id": "node --test", "outcome": "error", "seconds": 0.0,
                                    "detail": detail})
            progress.update(errors=1)
        progress.update(done=len(group))
        progress.close()
        results.append({"files": [{"file": name, "seconds": 0.0} for name in group],
                        "totals": dict(reader.totals), "code": code})
        failures.extend(reader.failures)
    totals = {key: sum(result["totals"].get(key, 0) for result in results)
              for key in ("tests", "pass", "skipped", "todo", "cancelled")}
    errors = sum(record["outcome"] == "error" for record in failures)
    test_failures = len(failures) - errors
    ok = not failures and all(result["code"] == 0 for result in results)
    return {"files": [record for result in results for record in result["files"]],
            "totals": {"tests": totals.get("tests", 0), "failures": test_failures, "errors": errors,
                       "skipped": totals.get("skipped", 0), "expected_failures": 0,
                       "unexpected_successes": 0},
            "failures": failures, "ok": ok, "wall_seconds": time.monotonic() - started}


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
    lines = ["suite %s: %d files, %d tests" % (suite_name, len(merged["files"]), totals["tests"]),
             "  passed %d, failed %d, errors %d, skipped %d, expected failures %d, unexpected successes %d"
             % (totals["tests"] - totals["failures"] - totals["errors"] - totals["skipped"]
                - totals["expected_failures"] - totals["unexpected_successes"],
                totals["failures"], totals["errors"], totals["skipped"],
                totals["expected_failures"], totals["unexpected_successes"]),
             "  wall %s, %d %s, %s" % (format_seconds(wall), jobs, "job" if jobs == 1 else "jobs", interpreter)]
    failures = merged["failures"]
    if failures:
        lines.append("failures (%d):" % len(failures))
        for record in failures[:MAX_PRINTED_FAILURES]:
            lines.append("  %s — %s" % (record["id"], record.get("detail") or "no detail"))
        if len(failures) > MAX_PRINTED_FAILURES:
            lines.append("  ... and %d more" % (len(failures) - MAX_PRINTED_FAILURES))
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
    parser.add_argument("--local", action="store_true",
                        help="run on this machine even when ~/.config/qorqut-tests/remote.json names a test machine")
    parser.add_argument("--_worker", default=None, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.serial and args.per_file:
        parser.error("--serial and --per-file are mutually exclusive")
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
    if VENV_PYTHON.is_file():
        return str(VENV_PYTHON)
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
        for name in suite_names:
            for file_name in suite_files(name, REPO_ROOT):
                selection[file_name] = None
    selection = dict(sorted(keep_matching(selection, args.patterns).items()))
    if args.list:
        return list_selection(selection, suite_names, args.changed)
    if not selection:
        print("no test files selected; nothing to run")
        return 0

    run_dir = RUNS_DIR / (time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + "-%d" % os.getpid())
    run_dir.mkdir(parents=True, exist_ok=True)
    python = resolve_python(args)
    cache = not args.no_cache
    if cache:
        PYCACHE_DIR.mkdir(parents=True, exist_ok=True)

    times = load_times()
    failed = 0
    summaries = []
    for suite_name in suite_names:
        files = [name for name in selection if name.startswith(SUITES[suite_name][0] + "/")]
        if not files:
            continue
        if SUITES[suite_name][1] == "node":
            merged = run_dashboard_files(files, args.jobs, run_dir, args.serial, args.per_file)
            slowest = ()
        else:
            merged = run_suite_files(suite_name, files, args.jobs, python, cache, args.installed,
                                     run_dir, args.serial, args.per_file)
            slowest = merged["tests"]
            for record in merged["files"]:
                times[record["file"]] = record["seconds"]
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
    (run_dir / "summary.txt").write_text("\n\n".join(summaries) + "\n")
    (run_dir / "run.json").write_text(json.dumps(
        {"format": 1, "suite": args.suite, "base": args.changed, "python": python, "jobs": args.jobs,
         "installed": args.installed, "selection": selection}, indent=1))
    return failed


if __name__ == "__main__":
    sys.exit(main())
