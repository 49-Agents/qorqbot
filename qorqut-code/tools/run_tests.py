#!/usr/bin/env python3
"""Run the test suites in a few long-lived workers: whole test files, balanced by the timing cache."""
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
IMPORTS_FORMAT = 3  # raise it when what a cached entry holds changes
RUNS_DIR = CACHE_HOME / "runs"
PYCACHE_DIR = CACHE_HOME / "pycache"

SUITES = {  # name: (test folder, kind)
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
SUITE_ORDER = tuple(SUITES)
TEST_PATTERN = "test*.py"
NODE_PATTERN = "*.test.js"
EMAIL_PACKAGE = "services/email-engine/engine_email"
# Host tests of the engine; the last two start the service, which launches it.
EMAIL_HOST_TESTS = ("test_mail_", "test_fastmail_", "test_google_gmail_", "test_google_contract.py",
                    "test_google_setup.py", "test_extension_contract_parts.py",
                    "test_server_first_start.py", "test_managed_retire_contract_retired.py")
TELEGRAM_PACKAGE = "qorqut-code/extensions/telegram/code/qorqut_telegram"
# Observed to load the extension by name while they run, which no import edge shows.
TELEGRAM_HOST_TESTS = ("test_managed_retire_contract_retired.py", "test_retired_storage.py",
                       "test_server_first_start.py", "test_telegram_carry_over.py",
                       "test_telegram_history_composition.py", "test_telegram_retained.py",
                       "test_telegram_tables.py", "test_telegram_tables_migration.py",
                       "test_trace_records.py")
AGENTIC_DEFAULTS = "qorqut-agentic/src/qorqut_agentic/resources/defaults/"
AGENTIC_NAME_WORDS = ("skill", "role", "catalog", "agentic")
PROGRESS_TAG = "@file "
CHROME_COMMANDS = ("google-chrome", "chromium", "chromium-browser")
BROWSER_SKIP = re.compile(r"playwright|chromium|chrome|browser", re.IGNORECASE)
# Finds Playwright and its browser the way the dashboard tests do.
PLAYWRIGHT_CHECK = """
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright')
const browser = process.env.CHROME_PATH || chromium.executablePath()
if (!require('fs').existsSync(browser)) throw Error('no browser at ' + browser)
"""
MAX_PRINTED_FAILURES = 50
FAILED = {"failed": "failures", "error": "errors", "unexpected_success": "unexpected_successes"}
TOTAL_KEYS = ("tests", "failures", "errors", "skipped", "expected_failures", "unexpected_successes")

TOOLS_DIR = Path(__file__).resolve().parent
CLIENT_GUARD = "qorqut-code/app/tests/no_real_clients.py"
RUNNER_FILE = Path(__file__).resolve().relative_to(REPO_ROOT).as_posix()
DASHBOARD_FILE_SECONDS = 300  # a dashboard file that never ends must not stop the suite


def _load_test_env():
    # Workers under -I lack the script's folder on sys.path.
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
    pass


def source_paths(repo_root):
    return [str(Path(path)) for path in _test_env_source_paths(repo_root)]


def default_jobs():
    return max(1, min(6, (os.cpu_count() or 2) - 2))


def measured_seconds(value):
    """Numeric strings of old caches count; anything unusable is 0."""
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


def _replace_file(path, text):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(text)
    temporary.replace(path)


def save_times(times):
    CACHE_HOME.mkdir(parents=True, exist_ok=True)
    _replace_file(TIMES_PATH, json.dumps({"format": 1, "files": times}, indent=1, sort_keys=True))


def relpath(path, repo_root):
    return Path(path).resolve().relative_to(Path(repo_root).resolve()).as_posix()


def suite_files(suite_name, repo_root):
    folder, kind = SUITES[suite_name]
    directory = Path(repo_root) / folder
    if not directory.is_dir():
        raise RunnerError("no test folder %s for suite %s" % (folder, suite_name))
    pattern = NODE_PATTERN if kind == "node" else TEST_PATTERN
    return sorted(f"{folder}/{name}" for name in os.listdir(directory) if fnmatch.fnmatch(name, pattern))


def file_name(path):
    return path.rsplit("/", 1)[-1]


def keep_matching(selection, patterns):
    return {path: reason for path, reason in selection.items() if not patterns or any(
        fnmatch.fnmatch(file_name(path), pattern) or pattern.lower() in path.lower() for pattern in patterns)}


def closure_roots(repo_root):
    root = Path(repo_root)
    roots = {name: root / folder for name, folder in (
        ("qorqut", "qorqut-code/app/qorqut"),
        ("qorqut_operations", "qorqut-code/qorqut-operations/qorqut_operations"),
        ("qorqut_context", "qorqut-code/qorqut-context/qorqut_context"),
        ("qorqut_agentic", "qorqut-agentic/src/qorqut_agentic"),
        ("qorqut_system", "qorqut-system/src/qorqut_system"),
        ("qorqut_docs_versioning", "dependencies/document-history/src/qorqut_docs_versioning"),
        ("engine_email", EMAIL_PACKAGE))}
    for package in sorted(root.glob("qorqut-code/extensions/*/code/*")):
        if (package / "__init__.py").is_file():
            roots.setdefault(package.name, package)
    return roots


def import_statements(tree):
    # Walks statement blocks only, which is much faster than ast.walk.
    queue = deque(tree.body)
    while queue:
        node = queue.popleft()
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            yield node
        for field in ("body", "orelse", "finalbody", "handlers", "cases"):
            queue.extend(getattr(node, field, ()))


class ImportScan:
    """Static import graph of a checkout; ``edges`` and ``reverse`` map repository-relative paths."""

    def __init__(self, repo_root, suite_names, use_cache=True):
        self.repo = Path(repo_root).resolve()
        self.roots = closure_roots(self.repo)
        self.suite_folders = [self.repo / SUITES[name][0] for name in suite_names if SUITES[name][1] == "python"]
        self._keys = {path: relpath(path, self.repo) for folder in [*self.roots.values(), *self.suite_folders]
                      for path in sorted(folder.rglob("*.py"))}
        self._known = {path.as_posix() for path in self._keys}
        # An added or removed file can change what an unchanged import means: the cache holds for one set of files.
        cached = self._load_cache(sorted(self._keys.values())) if use_cache else {}
        self.edges, self.reverse, changed = {}, {}, False
        for path, key in self._keys.items():
            status = path.stat()
            stamp = [status.st_mtime_ns, status.st_size]
            entry = cached.get(key)
            if entry and entry[:2] == stamp:
                self.edges[key] = list(entry[2])
            else:
                self.edges[key] = sorted(set(self._imports_of(path)))
                cached[key] = [*stamp, self.edges[key]]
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
            _replace_file(IMPORTS_PATH, json.dumps({"format": IMPORTS_FORMAT, "files": files}, sort_keys=True))
        except OSError:
            pass

    def _file(self, path):
        return path.as_posix() in self._known

    def _walk(self, directory, parts):
        """The files along a dotted path below ``directory``, or None when it names no scanned module."""
        files = []
        for index, part in enumerate(parts):
            package, module = directory / part / "__init__.py", directory / (part + ".py")
            if self._file(package):
                files.append(package)
                directory = directory / part
            elif self._file(module) and index == len(parts) - 1:
                files.append(module)
            else:
                return None
        return files

    def _resolve(self, dotted):
        parts = [part for part in dotted.split(".") if part]
        if not parts:
            return []
        if root := self.roots.get(parts[0]):
            top = root / "__init__.py"
            return ([top] if self._file(top) else []) + (self._walk(root, parts[1:]) or [])
        for folder in self.suite_folders:
            if (found := self._walk(folder, parts)) is not None:
                return found
        return []

    def _package_of(self, path):
        for name, root in self.roots.items():
            if path.is_relative_to(root):
                return ".".join((name, *path.relative_to(root).parts[:-1]))
        return None

    def _from_names(self, module_files, names):
        if not module_files or module_files[-1].name != "__init__.py":
            return []
        return [found for name in names for found in self._walk(module_files[-1].parent, [name]) or []]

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
        module = node.module or ""
        if node.level:
            package = self._package_of(path)
            parts = package.split(".") if package else []
            if not package or node.level - 1 > len(parts):
                return []
            module = ".".join(parts[:len(parts) - node.level + 1] + ([module] if module else []))
        files = self._resolve(module)
        return files + self._from_names(files, [alias.name for alias in node.names])

    def importers_of(self, keys):
        found, queue = set(keys), list(keys)
        while queue:
            for source in self.reverse.get(queue.pop(), ()):
                if source not in found:
                    found.add(source)
                    queue.append(source)
        return found

    def in_scanned_trees(self, path):
        absolute = self.repo / path
        return any(root == absolute or root in absolute.parents
                   for root in [*self.roots.values(), *self.suite_folders])


@functools.cache
def _documentation_paths():
    changes = TOOLS_DIR / "ci" / "changes.py"
    if not changes.is_file():  # a copy of the runner alone treats nothing as documentation
        return (), ()
    rules = runpy.run_path(str(changes))
    return rules["DOC_FILES"], rules["DOCS"]


def is_document(path):
    files, directories = _documentation_paths()
    return path in files or path.startswith(directories)


def all_suite_files(repo_root):
    files = set()
    for name in SUITE_ORDER:
        try:
            files.update(suite_files(name, repo_root))
        except RunnerError:
            continue
    return files


def email_consumers(scan, candidates):
    # The service launches the engine by name, and host tests also use stand-ins for it.
    hosts = ["qorqut-code/app/qorqut/mail_engine/supervisor.py"]
    hosts += [name for name in candidates if name.startswith(SUITES["app"][0] + "/")
              and file_name(name).startswith(EMAIL_HOST_TESTS)]
    reached = scan.importers_of(hosts)
    return [name for name in candidates if name.startswith(SUITES["email"][0] + "/") or name in reached]


def select_for_changed(changed, repo_root, suite_names, use_cache=True):
    """{test file: reason} for the changed repository-relative paths."""
    candidates = [name for suite in suite_names for name in suite_files(suite, repo_root)]
    if not candidates:
        return {}
    candidate_set = set(candidates)
    other_suites = all_suite_files(repo_root) - candidate_set
    selected = {}

    def select(reason, files):
        for name in files:
            selected.setdefault(name, reason)

    def of_suite(suite):
        return [name for name in candidates if name.startswith(SUITES[suite][0] + "/")]

    scan = ImportScan(repo_root, [name for name in suite_names if SUITES[name][1] == "python"], use_cache=use_cache)
    for path in map(str.strip, changed):
        if not path or is_document(path) or path.startswith(".github/"):
            continue
        if path in candidate_set:
            select("changed test file", [path])
            # In these suites a test file can be another's helper.
            if path.startswith((SUITES["email"][0] + "/", SUITES["telegram"][0] + "/")):
                select(f"imports {path}", candidate_set & scan.importers_of([path]))
        elif path in other_suites:
            continue
        elif path == RUNNER_FILE:
            select("the runner's own tests (loaded from the file, not imported)",
                   [name for name in candidates if file_name(name) == "test_run_tests.py"])
        elif path.endswith(".py") and scan.in_scanned_trees(path):
            key = relpath(Path(repo_root) / path, repo_root)
            if key not in scan.edges:  # its former importers are unknown, so everything runs
                select(f"removed or unscanned module: {path}", candidates)
                continue
            reached = scan.importers_of([key])
            select(f"imports {path}", [name for name in candidates if name in reached])
            if key.startswith(EMAIL_PACKAGE + "/"):
                select(f"email engine change: {path}", email_consumers(scan, candidates))
            if key.startswith(TELEGRAM_PACKAGE + "/"):
                # The host calls the package by name, which the graph cannot see.
                folder = SUITES["telegram"][0] + "/"
                select(f"telegram extension change: {path}",
                       [name for name in candidates
                        if name.startswith(folder) or file_name(name) in TELEGRAM_HOST_TESTS])
        elif path.startswith("qorqut-code/dashboard/"):
            select("dashboard change", of_suite("dashboard"))
        elif path.startswith(AGENTIC_DEFAULTS):
            select(f"agentic defaults change ({path})",
                   [name for name in candidates
                    if any(word in file_name(name).lower() for word in AGENTIC_NAME_WORDS)])
        else:
            select(f"unmapped change: {path}", candidates)
    return dict(sorted(selected.items()))


def git_changed_paths(base, repo_root=REPO_ROOT):
    """What BASE...HEAD, the index, the work tree and the untracked files change, without rename detection."""
    paths = {}
    diff = ("diff", "--name-only", "--no-renames")
    for arguments in ((*diff, f"{base}...HEAD"), diff, (*diff, "--cached"),
                      ("ls-files", "--others", "--exclude-standard")):
        result = subprocess.run(["git", "-C", str(repo_root), *arguments], capture_output=True, text=True)
        if result.returncode != 0:
            raise RunnerError("git %s failed: %s" % (" ".join(arguments), result.stderr.strip()))
        paths.update(dict.fromkeys(line for line in result.stdout.splitlines() if line.strip()))
    return list(paths)


def estimated_times(files, times):
    """Unknown files get the median of the selected known ones, else of all known ones, else 1."""
    known = positive_times(times)
    selected = [known[name] for name in files if name in known]
    median = statistics.median(selected or known.values()) if known else 1.0
    return {name: known.get(name, median) for name in files}


def plan_shards(files, times, jobs):
    """Longest first onto the least loaded worker; each worker's files stay alphabetical, as in discovery."""
    if not files:
        return []
    jobs = max(1, min(jobs, len(files)))
    estimate = estimated_times(files, times)
    loads, groups = [0.0] * jobs, [[] for _ in range(jobs)]
    for name in sorted(files, key=lambda name: (-estimate[name], name)):
        worker = min(range(jobs), key=lambda index: (loads[index], len(groups[index]), index))
        groups[worker].append(name)
        loads[worker] += estimate[name]
    return [sorted(group) for group in groups if group]


class RecordingResult(unittest.TextTestResult):
    def __init__(self, stream=None, descriptions=None, verbosity=None, durations=None):
        super().__init__(stream, descriptions, verbosity)
        self.records = []
        self._current = None
        self.pending_files = []
        self._reported_records = 0
        self.client_starts = None  # callable: file name -> the model clients it tried to start

    def _report_files(self):
        # A file's last class and module teardowns run when the next file starts, so it is closed only then.
        for record, on_complete in self.pending_files:
            names = self.client_starts(record["file"]) if self.client_starts else []
            if names:
                test = _client_start(Path(record["file"]).stem)
                detail = ("tried to start %s while this file ran, or in the set-up of the next file (arguments left out)"
                          % ", ".join(sorted(set(names))))
                self.failures.append((test, detail + "\n"))
                self.records.append({"id": test.id(), "outcome": "failed", "seconds": 0.0, "detail": detail})
            rows = self.records[self._reported_records:]
            for row in rows:
                row["file"] = record["file"]  # two files may collect the same test id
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
        detail = None if err is None else self.first_line(err[0], err[1])
        if self._current is not None:
            if self._current["outcome"] not in FAILED:  # the first failure of a test stays
                self._current["outcome"] = outcome
                if err is not None:
                    self._current["detail"] = detail
            return
        # Class and module fixtures report without startTest.
        identifier = test.id() if hasattr(test, "id") else str(test)
        if not identifier.startswith(("tearDownClass (", "tearDownModule (")):
            self._report_files()
        self.records.append({"id": identifier, "outcome": outcome, "seconds": 0.0, "detail": detail})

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
            self._mark(test, "failed" if issubclass(err[0], test.failureException) else "error", err)


def worker_streams():
    """The private stream for progress; whatever tests print goes to stderr, the worker's log."""
    protocol = os.dup(1)
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    return os.fdopen(protocol, "w", buffering=1, encoding="utf-8")


def load_file_suite(loader, module_name):
    """(suite, None), or (an empty suite, the error) for a file that does not load."""
    try:
        return loader.loadTestsFromName(module_name), None
    except Exception as error:
        return unittest.TestSuite(), RecordingResult.first_line(type(error), error)


def python_outcomes(records):
    outcomes = Counter(record["outcome"] for record in records)
    return {"failures": outcomes["failed"], "errors": outcomes["error"], "skipped": outcomes["skipped"],
            "expected_failures": outcomes["expected_failure"],
            "unexpected_successes": outcomes["unexpected_success"]}


class TimedFileSuite(unittest.TestSuite):
    def __init__(self, filename, suite, on_complete):
        super().__init__([suite])
        self.filename = filename
        self.on_complete = on_complete
        self.record = None

    def run(self, result, debug=False):
        started, before = time.monotonic(), result.testsRun
        try:
            return super().run(result, debug)
        finally:
            self.record = {"file": self.filename, "seconds": round(time.monotonic() - started, 3),
                           "tests": result.testsRun - before}
            result.pending_files.append((self.record, self.on_complete))


def load_client_guard():
    """Keep the worker from real Claude and Codex clients; must precede every product and test module."""
    early = sorted(name for name in sys.modules if name.startswith("qorqut") or name.split(".")[0] == "engine_email")
    if early:
        raise RunnerError("the client guard comes too late: %s already loaded" % ", ".join(early))
    path = REPO_ROOT / CLIENT_GUARD
    if not path.is_file():
        raise RunnerError("no client guard at %s; tests do not run without it" % CLIENT_GUARD)
    spec = importlib.util.spec_from_file_location("no_real_clients", path)
    guard = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = guard  # a test file's own import gets this one
    spec.loader.exec_module(guard)
    return guard


def run_worker(plan_path):
    plan = json.loads(Path(plan_path).read_text())
    protocol = worker_streams()
    folder = str(REPO_ROOT / plan["folder"])
    # Imports must work as under discovery: the suite folder is on the path and this script's folder is not.
    if sys.path and os.path.abspath(sys.path[0] or ".") == str(Path(__file__).resolve().parent):
        sys.path.pop(0)
    if folder not in sys.path:
        sys.path.insert(0, folder)
    guard = load_client_guard()
    loader = unittest.TestLoader()
    file_records, file_suites, started_on_load = [], [], {}

    def file_done(record):
        file_records.append(record)
        protocol.write("%s%s\n" % (PROGRESS_TAG, json.dumps(record)))

    for name in plan["files"]:
        module_name = Path(name).stem
        suite, load_error = load_file_suite(loader, module_name)
        if load_error is not None:
            suite = unittest.TestSuite([_load_failure(module_name, load_error)])
        started_on_load[name] = guard.attempts()
        file_suites.append(TimedFileSuite(name, suite, file_done))

    def client_starts(name):
        # A process that outlives its test counts for the file running when its call shows up.
        return started_on_load.pop(name, []) + guard.attempts()

    def make_result(*arguments):
        result = RecordingResult(*arguments)
        result.client_starts = client_starts
        return result

    runner = unittest.TextTestRunner(stream=sys.stderr, verbosity=1, resultclass=make_result)
    result = runner.run(unittest.TestSuite(file_suites))
    _replace_file(Path(plan["result"]), json.dumps({
        "format": 1, "worker": plan["worker"], "suite": plan["suite"], "folder": plan["folder"],
        "files": file_records, "tests": result.records,
        "totals": {"tests": result.testsRun, **python_outcomes(result.records)},
        "ok": result.wasSuccessful()}, indent=1))
    protocol.close()
    return 0


class _client_start(unittest.TestCase):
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
    def __init__(self, module_name, message):
        super().__init__("test_import_failed")
        self._module_name = module_name
        self._message = message

    def id(self):
        return "%s (import)" % self._module_name

    def test_import_failed(self):
        raise AssertionError(self._message)


class Progress:
    """One rewritten line on a terminal, a line per tenth of the files in a captured log."""

    def __init__(self, total, label="files"):
        self.total, self.label = total, label
        self.done = self.tests = self.failures = self.errors = self.tap_points = 0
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
        counted = (self.done, self.total, self.label)
        # Until the merged result arrives the figures are provisional: a worker can still die.
        if not final and self.tap_points:
            line = "%d/%d %s, %d TAP results received, %ds" % (*counted, self.tap_points, elapsed)
        elif not final and (self.done or self.tests):
            line = "unconfirmed: %d file reports, %d tests, %d failed, %d errors, %ds" % (
                self.done, self.tests, self.failures, self.errors, elapsed)
        else:
            line = "%d/%d %s, %d tests, %d failed, %d errors, %ds" % (
                *counted, self.tests, self.failures, self.errors, elapsed)
        if not self._terminal:
            percent = self.done * 100 // self.total if self.total else 100
            if not final and percent < self._last_percent + 10:
                return
            self._last_percent = percent
            sys.stderr.write(line + "\n")
        else:
            sys.stderr.write("\r%s%s" % (line, " " * max(0, self._last_line_length - len(line))))
            self._last_line_length = len(line)
            self._drawn = True
        sys.stderr.flush()

    def close(self, merged):
        with self.lock:
            totals = merged["totals"]
            self.done = len(merged["files"])
            self.tests, self.failures, self.errors = totals["tests"], totals["failures"], totals["errors"]
            self._draw(final=True)
            if self._drawn:
                sys.stderr.write("\n")
                sys.stderr.flush()


class WorkerHandle:
    def __init__(self, name, files, command, run_dir, env, progress):
        self.name, self.files, self.progress = name, files, progress
        self.log = open(run_dir / f"worker-{name}.log", "w", encoding="utf-8")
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
    """Installed runs inherit everything (-I ignores PYTHON* itself, child hosts still get them)."""
    env = dict(os.environ)
    if not installed:
        env = {name: value for name, value in env.items() if not name.startswith("PYTHON")}
        env["PYTHONPATH"] = os.pathsep.join(source_paths(repo_root))
    return env


def worker_command(python, cache, plan_path, installed=False):
    caching = ["-X", f"pycache_prefix={PYCACHE_DIR}"] if cache else ["-B"]
    return [python, "-I" if installed else "-s", *caching, str(Path(__file__).resolve()), "--_worker", str(plan_path)]


def run_suite_files(suite_name, files, jobs, python, cache, installed, run_dir, serial, per_file):
    started = time.monotonic()
    groups = ([files] if serial else [[name] for name in files] if per_file
              else plan_shards(files, load_times(), jobs))
    progress = Progress(sum(map(len, groups)))
    progress.update()
    env = child_environment(installed, REPO_ROOT)
    worker_files = {f"{suite_name}-{number}": group for number, group in enumerate(groups, 1)}
    results, exit_codes, active = {}, {}, []
    pending = deque(worker_files.items())
    concurrency = min(jobs, len(pending))
    try:
        while pending or active:
            while pending and len(active) < concurrency:
                name, group = pending.popleft()
                plan = {"suite": suite_name, "worker": name, "folder": SUITES[suite_name][0],
                        "files": group, "result": str(run_dir / f"result-{name}.json")}
                plan_path = run_dir / f"plan-{name}.json"
                plan_path.write_text(json.dumps(plan, indent=1))
                command = worker_command(python, cache, plan_path, installed)
                active.append(WorkerHandle(name, group, command, run_dir, env, progress))
            finished = [handle for handle in active if handle.process.poll() is not None]
            if not finished:
                time.sleep(0.05)
                continue
            for handle in finished:
                active.remove(handle)
                code = exit_codes[handle.name] = handle.harvest()
                try:
                    result = json.loads((run_dir / f"result-{handle.name}.json").read_text())
                except (OSError, ValueError):
                    result = None
                results[handle.name] = result
                if result is None:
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
    """A lower bound: fixture errors and skips are counted without having a test."""
    return max(0, totals["tests"] - sum(totals[key] for key in TOTAL_KEYS[1:]))


def worker_timings(result, planned, reported):
    """{file: seconds} worth caching; nothing when the worker's status and its counts disagree."""
    failures = Counter((row.get("file"), FAILED[row["outcome"]]) for row in result["tests"] if row["outcome"] in FAILED)
    failed_files = {name for name, _ in failures}
    if result["ok"] != (not failures) or not failed_files.issubset(planned):
        return {}
    totals = result.get("totals") or {}
    for key in FAILED.values():
        if totals.get(key, 0) != sum(failures[name, key] for name in failed_files):
            return {}
        if any(record[key] != failures[name, key] for name, record in reported.items()):
            return {}
    # A file has to show work: a passed test, or more tests run than skipped.
    ran = {row.get("file") for row in result["tests"] if row["outcome"] in ("passed", "expected_failure")}
    return {name: record["seconds"] for name, record in reported.items()
            if name not in failed_files and record["seconds"] > 0 and record["tests"] > 0
            and (name in ran or record["tests"] > record["skipped"])}


def merge_results(worker_results, worker_files, exit_codes=None):
    """A worker that died turns into an error for each file it did not report."""
    files, tests, errors, timings = [], [], [], {}
    passed, ok = 0, True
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
                passed += sum(map(minimum_passes, reported.values()))  # old workers: only file totals
            if code:
                errors.append(run_error(f"worker {name}", "exited with code %d after writing results" % code))
            else:
                timings.update(worker_timings(result, planned, reported))
        for planned_file in worker_files[name]:
            if planned_file in reported:
                continue
            message = ("worker %s exited without a result file" % name if result is None
                       else "worker %s left no result for this file" % name)
            if result is None and code is not None:
                message += " (exit code %d)" % code
            errors.append(run_error(planned_file, message))
    totals = {key: sum(record[key] for record in files) for key in TOTAL_KEYS}
    totals["errors"] += len(errors)
    failures = errors + [record for record in tests if record["outcome"] in FAILED]
    return {"files": files, "tests": tests, "totals": totals, "failures": failures, "timings": timings,
            "passed": passed, "ok": ok and not failures}


def _unquote(text):
    if text and text[0] == text[-1] and text[0] in "'\"":
        text = text[1:-1].replace("\\n", "\n")
    return text.splitlines()[0] if text else ""


class _TapScope:
    def __init__(self, indent):
        self.indent = indent
        self.points = 0
        self.failed = self.planned = False


class TapReader:
    counts = ("tests", "pass", "fail", "cancelled", "skipped", "todo")
    cancellation_types = ("cancelledByParent", "testTimeoutFailure", "testAborted")

    def __init__(self, progress):
        self.progress = progress
        self.failures, self.nested_failures, self.browser_skips = [], [], []
        self.totals = {}
        self._observed = Counter()
        self._top_level = _TapScope(0)
        self._scopes = [self._top_level]
        self._failed_child = self._file_number = self._in_stack = False
        self._invalid = self._outcome = self._yaml_indent = self._failure = None

    def _point(self, raw, body, indent):
        # Subtests and their plan are indented four spaces more than the parent point that follows them.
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
            # A file that hit --test-timeout is numbered by its place among the files; failureType confirms it.
            self._file_number = (bool(number) and not indent
                                 and re.match(r"not ok [0-9]+ - .*\.test\.js$", body) is not None)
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
        self._failure, self._in_stack = None, False
        if self._outcome == "fail":
            scope.failed = True
            self._failure = {"id": re.sub(r"^\d+ - ", "", body[6:].strip()), "outcome": "failed", "seconds": 0.0,
                             "detail": None, "raw": raw}
            (self.nested_failures if indent else self.failures).append(self._failure)
        self.progress.update(tap_points=1)

    def _diagnostic(self, body, indent):
        failure = self._failure
        if indent == self._yaml_indent:
            key, _, value = body.partition(":")
            if body == "...":
                self._yaml_indent = None
                if (failure and failure.get("suite") and failure.get("type") == "subtestsFailed"
                        and not self._failed_child):
                    self._invalid = "failed suite without a failed child"
            elif key == "type" and _unquote(value.strip()) == "suite" and self._outcome:
                # Node's totals count nested tests but not describe() wrappers.
                self._observed[self._outcome] -= 1
                self._observed["suites"] += 1
                self._outcome = None
                if failure:
                    failure["suite"] = True
            elif key == "failureType" and failure:
                failure["type"] = _unquote(value.strip())
                if failure["type"] == "testTimeoutFailure":
                    self._file_number = False
                if failure["type"] in self.cancellation_types:
                    failure["outcome"] = "error"
        if failure is None:
            return
        if body.startswith("error:") and failure["detail"] is None:
            value = body.split(":", 1)[1].strip()
            self._in_stack = value in ("|", "|-", "|+", ">", ">-", ">+")
            if not self._in_stack:
                failure["detail"] = _unquote(value)
        elif body.startswith("stack: |"):
            self._in_stack = True
        elif self._in_stack and body and failure["detail"] is None:
            failure["detail"] = body
            self._in_stack = False

    def feed(self, line):
        raw = line.rstrip("\r\n")
        body = raw.strip()
        indent = len(raw) - len(raw.lstrip())
        if self._yaml_indent is not None:  # multiline errors may look like points, plans or bailouts
            self._diagnostic(body, indent)
            return
        planned = self._top_level.planned
        if raw.startswith("# "):
            if not planned:  # console output can look like the final counts
                return
            field, _, value = raw[2:].partition(" ")
            if field in self.counts or field == "suites":
                if field in self.totals or not re.fullmatch(r"[0-9]+", value):
                    self._invalid = "invalid or duplicate %s count" % field
                else:
                    self.totals[field] = int(value)
                return
            if field == "duration_ms":
                return
        if planned and body:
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
        if self._invalid or self._file_number:
            return self._invalid or "out-of-order TAP results"
        if not self._top_level.planned:
            return "missing top-level TAP plan"
        totals, seen = self.totals, self._observed
        missing = [key for key in self.counts if key not in totals]
        if missing:
            return "missing %s" % ", ".join(missing)
        if not totals["tests"] or not self._top_level.points:
            return "no tests reported"
        if self._yaml_indent is not None:
            return "unterminated TAP diagnostics"
        if totals["tests"] != sum(totals[key] for key in self.counts[1:]):
            return "inconsistent test totals"
        if (any(totals[key] != seen[key] for key in ("pass", "skipped", "todo"))
                or totals["fail"] + totals["cancelled"] != seen["fail"]
                or ("suites" in totals and totals["suites"] != seen["suites"])):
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
        lines = [line.strip() for line in log_path.read_text(encoding="utf-8", errors="replace").splitlines()
                 if line.strip()]
        detail = next((line for line in lines if "error" in line.lower() or "exception" in line.lower()),
                      lines[0] if lines else "")
        if detail:
            message += ": " + detail
    return run_error(", ".join(group), message)


def _node():
    node = shutil.which("node")
    if node is None:
        raise RunnerError("node is not on PATH; the dashboard suite needs it")
    return node


def browser_problems():
    problems = []
    node = _node()
    broken = "Playwright with Chromium is missing or broken: %s"
    try:
        check = subprocess.run([node, "-e", PLAYWRIGHT_CHECK], cwd=str(REPO_ROOT / SUITES["dashboard"][0]),
                               capture_output=True, encoding="utf-8", errors="replace", timeout=60)
        if check.returncode:
            problems.append(broken % next(
                (line.strip() for line in check.stderr.splitlines() if re.match(r"\w*Error\b", line)),
                "node exited with status %d" % check.returncode))
    except (OSError, subprocess.TimeoutExpired) as error:
        problems.append(broken % error)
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
    node = _node()
    groups = [[name] for name in files] if per_file else [sorted(files)] if files else []
    completed, errors, failures, unconfirmed, browser_skips = [], [], [], [], []
    totals = Counter()
    started = time.monotonic()
    progress = Progress(len(files), "files" if len(files) > 1 else "file")
    progress.update()
    for number, group in enumerate(groups, 1):
        reader = TapReader(progress)
        # --test-timeout fails a test but leaves its timers, which would keep the file open without force-exit.
        command = [node, "--test", "--test-reporter=tap",
                   "--test-concurrency=%d" % (1 if serial or per_file else jobs),
                   "--test-timeout=%d" % (DASHBOARD_FILE_SECONDS * 1000), "--test-force-exit",
                   *(str(REPO_ROOT / name) for name in group)]
        log_path = run_dir / f"worker-dashboard-{number}.log"
        invalid_utf8 = False
        with open(log_path, "wb", buffering=0) as log, subprocess.Popen(
                command, stdout=subprocess.PIPE, stderr=log, cwd=str(REPO_ROOT)) as process:
            for data in process.stdout:
                log.write(data)  # the original bytes, kept even when the run is aborted
                try:
                    line = data.decode("utf-8")
                except UnicodeDecodeError:
                    invalid_utf8 = True
                    line = data.decode("utf-8", errors="backslashreplace")
                reader.feed(line)
            code = process.wait()
        if invalid_utf8:  # keep the bytes as .raw and leave a readable log
            raw = log_path.replace(log_path.with_suffix(".raw"))
            log_path.write_bytes(raw.read_bytes().decode("utf-8", errors="backslashreplace").encode("utf-8"))
        browser_skips += reader.browser_skips
        observed = reader.failures + reader.nested_failures
        problem = "invalid UTF-8" if invalid_utf8 else reader.problem()
        if problem:
            unconfirmed += observed
            errors.append(node_error(group, code, log_path, problem, observed))
            continue
        totals.update(reader.totals)
        completed += [{"file": name, "seconds": 0.0} for name in group]
        before = len(errors) + len(failures)
        for record in observed:
            if record.get("suite"):
                if record.get("type") != "subtestsFailed":  # else it only repeats its children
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
             % (passed, *(totals[key] for key in TOTAL_KEYS[1:])),
             "  wall %s, %d %s, %s" % (format_seconds(wall), jobs, "job" if jobs == 1 else "jobs", interpreter)]

    def detailed(records, identifier):
        lines.extend("  %s — %s" % (record[identifier], record.get("detail") or "no detail")
                     for record in records[:MAX_PRINTED_FAILURES])

    def slowest(title, records, count, identifier):
        lines.append(title)
        ordered = sorted(records, key=lambda record: -record["seconds"])[:count]
        lines.extend("  %7.2fs %s" % (record["seconds"], record[identifier]) for record in ordered)

    if "browser_skips" in merged:
        lines.append("  skipped for lack of a browser: %d" % len(merged["browser_skips"]))
    if "browser_problems" in merged:
        problems = list(merged["browser_problems"])
        if skips := merged["browser_skips"]:
            problems.append("%d cases were skipped for lack of a browser:" % len(skips))
            problems += ["  " + skip for skip in skips[:MAX_PRINTED_FAILURES]]
        if problems:
            lines.append("browser requirement NOT met:")
            lines += ["  " + problem for problem in problems]
        else:
            lines.append("browser requirement met: Playwright and Chrome found, no case skipped for lack of a browser")
    if merged.get("cancelled"):
        lines.append("  cancelled %d (included in errors)" % merged["cancelled"])
    if merged.get("unconfirmed"):
        lines.append("unconfirmed failures from incomplete TAP:")
        detailed(merged["unconfirmed"], "raw")
    if failures := merged["failures"]:
        lines.append("failures (%d):" % len(failures))
        detailed(failures, "id")
        if len(failures) > MAX_PRINTED_FAILURES:
            lines.append("  ... and %d more" % (len(failures) - MAX_PRINTED_FAILURES))
    elif not merged.get("ok", True):
        lines.append("worker reported failure without a failing test record")
    else:
        lines.append("no failures")
    if any(record["seconds"] > 0 for record in merged["files"]):
        slowest("slowest files:", merged["files"], 15, "file")
    if slowest_tests:
        slowest("slowest tests:", slowest_tests, 30, "id")
    lines.append(f"run directory: {run_dir}")
    return "\n".join(lines)


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Run the Qorqut test suites in a few long-lived worker processes.")
    parser.add_argument("--suite", choices=SUITE_ORDER + ("all",), default="app",
                        help="which suite to run (default: app)")
    parser.add_argument("--jobs", type=int, help="worker processes (default: max(1, min(6, cpu_count - 2)))")
    parser.add_argument("--changed", nargs="?", const="origin/dev", metavar="BASE",
                        help="run only the test files affected by the change (BASE defaults to origin/dev)")
    parser.add_argument("--list", action="store_true", help="print the selection with reasons and exit")
    parser.add_argument("-k", dest="patterns", action="append", default=[], metavar="PATTERN",
                        help="keep only files whose name matches PATTERN (repeatable)")
    parser.add_argument("--serial", action="store_true", help="one process for the whole suite")
    parser.add_argument("--per-file", action="store_true", help="one process per file")
    parser.add_argument("--no-cache", action="store_true", help="children run with -B (no bytecode)")
    parser.add_argument("--python", help="interpreter for the workers")
    parser.add_argument("--installed", action="store_true",
                        help="the packages are installed in the interpreter's environment: workers run with -I "
                             "and get no checkout PYTHONPATH")
    parser.add_argument("--require-browser", action="store_true",
                        help="fail the dashboard suite when a browser tool is missing or a browser case was skipped")
    parser.add_argument("--local", action="store_true",
                        help="run on this machine even when ~/.config/qorqut-tests/remote.json names a test machine")
    parser.add_argument("--_worker", help=argparse.SUPPRESS)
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
    if chosen := args.python or os.environ.get("QORQUT_TEST_PYTHON"):
        return chosen
    python = _test_env.venv_python(_test_env.default_venv())
    return str(python) if python.is_file() else sys.executable


def list_selection(selection, suites, base):
    where = f" (changed against {base})" if base else ""
    print("selected %d file%s for suite%s %s%s:" % (
        len(selection), "" if len(selection) == 1 else "s",
        "" if len(suites) == 1 else "s", " ".join(suites), where))
    for name, reason in selection.items():
        print(f"  {name} — {reason or 'suite'}")
    if not selection:
        print("  (nothing)")
    return 0


def main(argv=None):
    args = parse_args(argv)
    if args._worker is not None:
        return run_worker(args._worker)
    if not args.local:
        import remote_tests
        code = remote_tests.run(list(sys.argv[1:] if argv is None else argv), REPO_ROOT)
        if code is not None:
            return code
    try:
        return _run(args)
    except KeyboardInterrupt:
        print("run_tests: interrupted", file=sys.stderr)
        return 130
    except RunnerError as error:
        print(f"run_tests: {error}", file=sys.stderr)
        return 2


def _run(args):
    suite_names = list(SUITE_ORDER) if args.suite == "all" else [args.suite]
    if args.changed:
        selection = select_for_changed(git_changed_paths(args.changed), REPO_ROOT, suite_names)
    else:
        selection, empty = {}, []
        whole = not args.patterns and not args.list  # only a whole run may not come up empty
        for name in suite_names:
            folder = SUITES[name][0]
            files = [] if whole and not (REPO_ROOT / folder).is_dir() else suite_files(name, REPO_ROOT)
            if whole and not files:
                empty.append(f"run_tests: suite {name} has no test file in {folder}")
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
        folder, kind = SUITES[suite_name]
        files = [name for name in selection if name.startswith(folder + "/")]
        if not files:
            continue
        if kind == "node":
            problems = browser_problems() if args.require_browser else None
            merged = run_dashboard_files(files, args.jobs, run_dir, args.serial, args.per_file)
            if problems is not None:
                merged["browser_problems"] = problems
                if problems or merged["browser_skips"]:
                    failed = 1
            slowest, interpreter = (), "node --test"
        else:
            merged = run_suite_files(suite_name, files, args.jobs, python, cache, args.installed,
                                     run_dir, args.serial, args.per_file)
            slowest, interpreter = merged["tests"], f"python {python}"
            times.update(merged["timings"])
            save_times(times)
        wall = merged.get("wall_seconds", sum(record["seconds"] for record in merged["files"]))
        summary = format_summary(suite_name, merged, wall, 1 if args.serial else args.jobs, interpreter,
                                 run_dir, slowest)
        print(summary)
        summaries.append(summary)
        totals = merged["totals"]
        if not merged.get("ok", True) or any(totals[key] for key in FAILED.values()):
            failed = 1
    (run_dir / "summary.txt").write_text("\n\n".join(summaries) + "\n", encoding="utf-8")
    (run_dir / "run.json").write_text(json.dumps(
        {"format": 1, "suite": args.suite, "base": args.changed, "python": python, "jobs": args.jobs,
         "installed": args.installed, "selection": selection}, indent=1))
    return failed


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8", errors="backslashreplace")
    sys.exit(main())
