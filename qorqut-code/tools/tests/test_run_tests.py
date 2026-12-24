"""The parallel test runner's own behaviour: sharding, change selection, arguments, merging.

``tools/run_tests.py`` spreads test files over worker processes by cached seconds, selects the
files affected by a change with a static import scan, and merges the workers' machine-readable
result files. These tests cover the pure parts of that on a tiny fake checkout; the whole
pipeline is exercised by running the runner itself.
"""
import importlib.util
import io
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("run_tests", Path(__file__).resolve().parents[1] / "run_tests.py")
run_tests = importlib.util.module_from_spec(spec)
spec.loader.exec_module(run_tests)


def write(path, text=""):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def fake_repository(root):
    """A tiny checkout with the suite layout of the real one: packages, tests, dashboard."""
    write(root / "qorqut-code/app/qorqut/__init__.py")
    write(root / "qorqut-code/app/qorqut/account.py", "from . import store\nfrom qorqut_system import private_files\n")
    write(root / "qorqut-code/app/qorqut/store.py")
    write(root / "qorqut-system/src/qorqut_system/__init__.py")
    write(root / "qorqut-system/src/qorqut_system/private_files.py")
    write(root / "qorqut-code/app/tests/test_account.py", "import qorqut.account\nfrom qorqut.store import thing\n")
    write(root / "qorqut-code/app/tests/test_plain.py", "import os\nimport unittest\n")
    write(root / "qorqut-code/app/tests/helper.py", "import qorqut.account\n")
    write(root / "qorqut-code/app/tests/test_through_helper.py", "import helper\n")
    write(root / "qorqut-code/app/tests/test_system_layer.py", "from qorqut_system import private_files\n")
    write(root / "qorqut-code/app/tests/test_skill_gate.py", "import unittest\n")
    write(root / "qorqut-code/tools/tests/test_export.py", "import unittest\n")
    write(root / "qorqut-code/tools/tests/test_run_tests.py", "import unittest\n")
    write(root / "qorqut-code/dashboard/tests/panel.test.js", "// a node test\n")
    write(root / "qorqut-agentic/src/qorqut_agentic/resources/defaults/skills/global-worker.yaml", "role: 1\n")
    write(root / "qorqut-code/docs/guide.md", "text\n")
    write(root / "README.md", "text\n")
    return root


class Sharding(unittest.TestCase):
    """Files spread over workers by cached seconds, longest first, greedy to the least loaded."""

    def test_balance_by_cached_seconds(self):
        files = ["a.py", "b.py", "c.py", "d.py", "e.py"]
        times = {"a.py": 10.0, "b.py": 5.0, "c.py": 4.0, "d.py": 2.0, "e.py": 1.0}
        groups = run_tests.plan_shards(files, times, 2)
        # a(10) opens a worker; b(5), c(4) and d(2) load the other to 11; e(1) tops the first to 11.
        self.assertEqual([sorted(group) for group in groups],
                         [["a.py", "e.py"], ["b.py", "c.py", "d.py"]])
        loads = [sum(times[name] for name in group) for group in groups]
        self.assertEqual(loads, [11.0, 11.0])

    def test_unknown_files_get_the_median_of_known_selection(self):
        files = ["a.py", "b.py", "c.py"]
        # Two known files of 10 and 20 seconds put the unknown file at the median 15.
        times = {"a.py": 10.0, "b.py": 20.0}
        groups = run_tests.plan_shards(files, times, 2)
        self.assertEqual(groups, [["b.py"], ["a.py", "c.py"]])

    def test_more_jobs_than_files_gives_one_file_per_worker(self):
        groups = run_tests.plan_shards(["only.py"], {"only.py": 3.0}, 4)
        self.assertEqual(groups, [["only.py"]])

    def test_files_within_a_group_stay_alphabetical(self):
        files = ["z.py", "m.py", "a.py"]
        groups = run_tests.plan_shards(files, {}, 1)
        self.assertEqual(groups, [["a.py", "m.py", "z.py"]])

    def test_no_files_and_no_known_times(self):
        self.assertEqual(run_tests.plan_shards([], {}, 3), [])
        self.assertEqual(run_tests.plan_shards(["a.py"], {}, 1), [["a.py"]])


class Selection(unittest.TestCase):
    """The changed-file mapping: test files, import closures, the table, unmapped changes."""

    def setUp(self):
        self.root = fake_repository(Path(tempfile.mkdtemp(prefix="run-tests-selection ")))
        self.addCleanup(shutil.rmtree, self.root, True)

    def select(self, changed, suites=("app",)):
        return run_tests.select_for_changed(list(changed), self.root, list(suites), use_cache=False)

    def test_a_changed_test_file_selects_itself(self):
        self.assertEqual(list(self.select(["qorqut-code/app/tests/test_plain.py"])),
                         ["qorqut-code/app/tests/test_plain.py"])

    def test_a_changed_module_selects_the_files_whose_closure_reaches_it(self):
        # test_account imports qorqut.store directly; helper imports qorqut.account which imports
        # store, so test_through_helper reaches it transitively; test_plain imports nothing of it.
        selection = self.select(["qorqut-code/app/qorqut/store.py"])
        self.assertEqual(sorted(selection),
                         ["qorqut-code/app/tests/test_account.py",
                          "qorqut-code/app/tests/test_through_helper.py"])
        self.assertTrue(selection["qorqut-code/app/tests/test_account.py"]
                        .startswith("imports qorqut-code/app/qorqut/store.py"))

    def test_a_changed_suite_helper_selects_its_importers(self):
        selection = self.select(["qorqut-code/app/tests/helper.py"])
        self.assertEqual(list(selection), ["qorqut-code/app/tests/test_through_helper.py"])

    def test_a_changed_system_layer_module_selects_importers_from_another_package(self):
        selection = self.select(["qorqut-system/src/qorqut_system/private_files.py"])
        # qorqut.account imports private_files, so test_account reaches it directly and
        # test_through_helper reaches it through helper -> qorqut.account.
        self.assertEqual(sorted(selection),
                         ["qorqut-code/app/tests/test_account.py",
                          "qorqut-code/app/tests/test_system_layer.py",
                          "qorqut-code/app/tests/test_through_helper.py"])

    def test_dashboard_changes_select_the_dashboard_tests(self):
        selection = self.select(["qorqut-code/dashboard/css/app.css"], suites=("app", "dashboard"))
        self.assertEqual(list(selection), ["qorqut-code/dashboard/tests/panel.test.js"])
        self.assertIn("dashboard", selection["qorqut-code/dashboard/tests/panel.test.js"])

    def test_agentic_defaults_changes_select_name_matched_files(self):
        selection = self.select(
            ["qorqut-agentic/src/qorqut_agentic/resources/defaults/skills/global-worker.yaml"])
        self.assertEqual(list(selection), ["qorqut-code/app/tests/test_skill_gate.py"])

    def test_documentation_only_changes_select_nothing(self):
        self.assertEqual(self.select(["README.md", "qorqut-code/docs/guide.md"]), {})

    def test_ci_configuration_selects_nothing(self):
        selection = self.select([".github/workflows/checks.yml"], suites=("app", "tools"))
        self.assertEqual(selection, {})

    def test_the_runners_own_change_selects_its_unit_tests(self):
        selection = self.select([run_tests.RUNNER_FILE], suites=("app", "tools"))
        self.assertEqual(list(selection), ["qorqut-code/tools/tests/test_run_tests.py"])
        self.assertIn("runner's own tests", selection["qorqut-code/tools/tests/test_run_tests.py"])

    def test_another_suites_test_file_selects_nothing_here(self):
        self.assertEqual(self.select(["qorqut-code/tools/tests/test_export.py"]), {})

    def test_a_removed_module_selects_every_file_of_the_suite(self):
        (self.root / "qorqut-code/app/qorqut/store.py").unlink()
        selection = self.select(["qorqut-code/app/qorqut/store.py"])
        self.assertEqual(sorted(selection), sorted(run_tests.suite_files("app", self.root)))
        self.assertIn("removed or unscanned module", selection["qorqut-code/app/tests/test_plain.py"])

    def test_an_unmapped_change_selects_every_file_of_the_suites(self):
        selection = self.select(["pyproject.toml"], suites=("app",))
        self.assertEqual(sorted(selection), sorted(
            name for name in run_tests.suite_files("app", self.root)))
        self.assertIn("unmapped change", selection["qorqut-code/app/tests/test_plain.py"])

    def test_documents_do_not_deselect_the_rest_of_a_change(self):
        selection = self.select(["README.md", "qorqut-code/app/tests/test_plain.py"])
        self.assertEqual(list(selection), ["qorqut-code/app/tests/test_plain.py"])

    def test_the_selection_covers_only_the_suites_asked_for(self):
        selection = self.select(["qorqut-code/tools/tests/test_export.py"])
        self.assertEqual(selection, {})


class ArgumentParsing(unittest.TestCase):
    """The command line of the runner."""

    def test_defaults(self):
        args = run_tests.parse_args([])
        self.assertEqual((args.suite, args.serial, args.per_file, args.installed, args.changed),
                         ("app", False, False, False, None))
        self.assertEqual(args.jobs, run_tests.default_jobs())
        self.assertEqual(args.patterns, [])

    def test_explicit_values_and_repeatable_patterns(self):
        args = run_tests.parse_args(["--suite", "system", "--jobs", "3", "-k", "account",
                                     "-k", "lookup", "--python", "/bin/false", "--installed"])
        self.assertEqual((args.suite, args.jobs, args.patterns, args.python, args.installed),
                         ("system", 3, ["account", "lookup"], "/bin/false", True))

    def test_changed_defaults_to_origin_dev_and_accepts_a_base(self):
        self.assertEqual(run_tests.parse_args(["--changed"]).changed, "origin/dev")
        self.assertEqual(run_tests.parse_args(["--changed", "main"]).changed, "main")
        self.assertEqual(run_tests.parse_args(["--changed", "--list"]).changed, "origin/dev")

    def test_conflicting_modes_are_refused(self):
        with self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
            run_tests.parse_args(["--serial", "--per-file"])
        with self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
            run_tests.parse_args(["--jobs", "0"])

    def test_modes(self):
        self.assertTrue(run_tests.parse_args(["--per-file"]).per_file)
        self.assertTrue(run_tests.parse_args(["--serial"]).serial)
        self.assertTrue(run_tests.parse_args(["--no-cache"]).no_cache)


def worker_result(worker, files, tests):
    return {"format": 1, "worker": worker, "suite": "app", "folder": "qorqut-code/app/tests",
            "files": files, "tests": tests, "totals": None, "ok": True}


class Merging(unittest.TestCase):
    """Worker result files merge into one picture; a dead worker becomes errors per file."""

    def test_totals_and_failure_records_merge(self):
        first = worker_result("app-1", [
            {"file": "a.py", "seconds": 2.0, "tests": 3, "failures": 1, "errors": 0, "skipped": 0,
             "expected_failures": 0, "unexpected_successes": 0}], [
            {"id": "a.T1", "outcome": "passed", "seconds": 0.5, "detail": None},
            {"id": "a.T2", "outcome": "failed", "seconds": 1.5, "detail": "AssertionError: no"},
            {"id": "a.T3", "outcome": "passed", "seconds": 0.1, "detail": None}])
        second = worker_result("app-2", [
            {"file": "b.py", "seconds": 1.0, "tests": 1, "failures": 0, "errors": 0, "skipped": 1,
             "expected_failures": 0, "unexpected_successes": 0}], [
            {"id": "b.T1", "outcome": "skipped", "seconds": 0.0, "detail": None}])
        merged = run_tests.merge_results({"app-1": first, "app-2": second},
                                        {"app-1": ["a.py"], "app-2": ["b.py"]})
        self.assertEqual(merged["totals"], {"tests": 4, "failures": 1, "errors": 0, "skipped": 1,
                                            "expected_failures": 0, "unexpected_successes": 0})
        self.assertEqual([record["id"] for record in merged["failures"]], ["a.T2"])
        self.assertEqual(merged["files"][0]["seconds"], 2.0)

    def test_a_worker_without_a_result_file_errors_all_its_files(self):
        merged = run_tests.merge_results({"app-1": None}, {"app-1": ["a.py", "b.py"]})
        self.assertEqual(merged["totals"]["errors"], 2)
        self.assertEqual(len(merged["failures"]), 2)
        self.assertTrue(all("exited without a result file" in record["detail"]
                            for record in merged["failures"]))

    def test_a_worker_that_missed_files_errors_only_those(self):
        partial = worker_result("app-1", [
            {"file": "a.py", "seconds": 1.0, "tests": 1, "failures": 0, "errors": 0, "skipped": 0,
             "expected_failures": 0, "unexpected_successes": 0}], [])
        merged = run_tests.merge_results({"app-1": partial}, {"app-1": ["a.py", "b.py"]})
        self.assertEqual(merged["totals"]["errors"], 1)
        self.assertEqual(merged["failures"][0]["id"], "b.py")

    def test_unexpected_successes_count_as_failures(self):
        result = worker_result("app-1", [
            {"file": "a.py", "seconds": 1.0, "tests": 1, "failures": 0, "errors": 0, "skipped": 0,
             "expected_failures": 0, "unexpected_successes": 1}], [
            {"id": "a.T1", "outcome": "unexpected_success", "seconds": 0.1, "detail": None}])
        merged = run_tests.merge_results({"app-1": result}, {"app-1": ["a.py"]})
        self.assertEqual(merged["failures"][0]["id"], "a.T1")


class WorkerResults(unittest.TestCase):
    """The worker's recording result remains a normal TextTestRunner result."""

    def test_text_runner_records_outcomes_and_timed_file_suite_counts(self):
        class Sample(unittest.TestCase):
            def test_pass(self):
                pass

            def test_failure(self):
                self.fail("expected failure")

            @unittest.skip("not run")
            def test_skip(self):
                pass

            def test_multiple_failed_subtests_count_once(self):
                with self.subTest(index=1):
                    self.fail("first subtest")
                with self.subTest(index=2):
                    self.fail("second subtest")

        records = []
        file_suite = run_tests.TimedFileSuite(
            "test_sample.py", unittest.defaultTestLoader.loadTestsFromTestCase(Sample), records.append)
        result = unittest.TextTestRunner(stream=io.StringIO(), resultclass=run_tests.RecordingResult).run(
            unittest.TestSuite([file_suite]))

        self.assertEqual(result.testsRun, 4)
        self.assertEqual(len(result.failures), 3)
        self.assertEqual(len(result.skipped), 1)
        self.assertEqual(records[0]["file"], "test_sample.py")
        self.assertEqual((records[0]["tests"], records[0]["failures"], records[0]["skipped"]),
                         (4, 2, 1))
        self.assertEqual((records[0]["expected_failures"], records[0]["unexpected_successes"]), (0, 0))
        self.assertGreaterEqual(records[0]["seconds"], 0)
        outcomes = {record["outcome"] for record in result.records}
        self.assertEqual(outcomes, {"passed", "failed", "skipped"})
        self.assertIn("AssertionError: expected failure",
                      next(record["detail"] for record in result.records if record["outcome"] == "failed"))

    def test_installed_workers_use_python_isolated_mode(self):
        command = run_tests.worker_command("python", True, Path("plan.json"), installed=True)
        self.assertEqual(command[:2], ["python", "-I"])
        self.assertIn("-X", command)

    def test_installed_environment_is_kept_for_host_processes(self):
        # The old CI line ran the tests with -I (which ignores PYTHON* for the test process itself) but
        # left the step's PYTHONPATH in the environment: host processes started by a test import the fake
        # driver from there. The runner keeps exactly that.
        with patch.dict("os.environ", {"PYTHONPATH": "/tests", "PYTHONHOME": "/ignored",
                                       "KEEP_ME": "yes"}):
            environment = run_tests.child_environment(True, Path("/repo"))
        self.assertEqual(environment["KEEP_ME"], "yes")
        self.assertEqual(environment["PYTHONPATH"], "/tests")

    def test_source_environment_clears_python_variables_and_sets_pythonpath(self):
        with patch.dict("os.environ", {"PYTHONPATH": "/ignored", "PYTHONHOME": "/ignored",
                                       "KEEP_ME": "yes"}):
            with patch.object(run_tests, "source_paths", lambda root: ["/repo/app"]):
                environment = run_tests.child_environment(False, Path("/repo"))
        self.assertEqual(environment["KEEP_ME"], "yes")
        self.assertEqual(environment["PYTHONPATH"], "/repo/app")
        self.assertFalse(any(name.startswith("PYTHON") and name != "PYTHONPATH"
                             for name in environment))

    def test_source_workers_keep_checkout_pythonpath_enabled(self):
        command = run_tests.worker_command("python", True, Path("plan.json"))
        self.assertEqual(command[:2], ["python", "-s"])


class DashboardParsing(unittest.TestCase):
    """node --test's TAP stream: failing tests with their first error line, and the totals."""

    class Quiet:
        def update(self, **kwargs):
            pass

    def parse(self, stream):
        reader = run_tests.TapReader(self.Quiet())
        for line in stream.splitlines():
            reader.feed(line + "\n")
        return reader

    def test_failing_tests_carry_their_first_error_line(self):
        reader = self.parse("TAP version 13\n"
                            "ok 1 - a passing test\n"
                            "not ok 2 - a failing test\n"
                            "  ---\n"
                            "  error: 'Expected 2 but got 3'\n"
                            "  stack: |\n"
                            "    Error: Expected 2 but got 3\n"
                            "        at Test.run (node:test:400:1)\n"
                            "  ...\n"
                            "not ok 3 - stack only\n"
                            "  ---\n"
                            "  stack: |\n"
                            "    Error: boom\n"
                            "  ...\n"
                            "1..3\n"
                            "# tests 3\n"
                            "# pass 1\n"
                            "# fail 2\n")
        self.assertEqual([record["id"] for record in reader.failures],
                         ["a failing test", "stack only"])
        self.assertEqual(reader.failures[0]["detail"], "Expected 2 but got 3")
        self.assertEqual(reader.failures[1]["detail"], "Error: boom")
        self.assertEqual(reader.totals, {"tests": 3, "pass": 1, "fail": 2})

    def test_quoted_numbers_and_names_are_unwrapped(self):
        reader = self.parse("not ok 4 - 12 something\n  error: 42\n")
        self.assertEqual(reader.failures[0]["id"], "12 something")
        self.assertEqual(reader.failures[0]["detail"], "42")

    def test_block_error_uses_its_first_line(self):
        reader = self.parse("not ok 1 - block error\n  error: |\n    Error: first line\n    more detail\n")
        self.assertEqual(reader.failures[0]["detail"], "Error: first line")

    def test_indented_subtests_do_not_count_as_failures(self):
        reader = self.parse("not ok 1 - parent\n    not ok 1 - nested\n  ...\n")
        self.assertEqual([record["id"] for record in reader.failures], ["parent"])


class GitChanges(unittest.TestCase):
    """The change list behind --changed: commits since the base plus the working tree, both sides of a rename."""

    def git(self, root, *arguments):
        subprocess.run(["git", "-C", str(root), "-c", "user.name=runner-test",
                        "-c", "user.email=runner-test@example.com", *arguments],
                       check=True, capture_output=True)

    def test_a_rename_reports_the_old_and_the_new_path(self):
        root = Path(tempfile.mkdtemp(prefix="run-tests-git "))
        self.addCleanup(shutil.rmtree, root, True)
        self.git(root, "init", "-q")
        write(root / "a.py", "value = 1\n")
        self.git(root, "add", "a.py")
        self.git(root, "commit", "-q", "-m", "first")
        self.git(root, "mv", "a.py", "b.py")           # staged rename
        paths = run_tests.git_changed_paths("HEAD", root)
        self.assertIn("a.py", paths)
        self.assertIn("b.py", paths)


class Summary(unittest.TestCase):
    """The final summary: totals, wall time, failures with their first line, the 15 slowest files."""

    def test_totals_failures_and_the_slowest_files(self):
        files = [{"file": "f%02d.py" % index, "seconds": float(index), "tests": 1,
                  "failures": 0, "errors": 0, "skipped": 0, "expected_failures": 0,
                  "unexpected_successes": 0} for index in range(20)]
        failure = {"id": "test_a.T", "outcome": "failed", "seconds": 0.5,
                   "detail": "AssertionError: no"}
        merged = {"files": files, "tests": [failure], "failures": [failure],
                  "totals": {"tests": 20, "failures": 1, "errors": 0, "skipped": 0,
                             "expected_failures": 0, "unexpected_successes": 0}}
        text = run_tests.format_summary("app", merged, 65, 3, "python /venv/bin/python",
                                        Path("/runs/x"))
        self.assertIn("suite app: 20 files, 20 tests", text)
        self.assertIn("passed 19, failed 1", text)
        self.assertIn("wall 1m05s, 3 jobs, python /venv/bin/python", text)
        self.assertIn("test_a.T \u2014 AssertionError: no", text)
        slowest = [line for line in text.splitlines() if line.strip().endswith(".py")]
        self.assertEqual(len(slowest), 15)             # the slowest 15, not all 20
        self.assertIn("f19.py", text)
        self.assertNotIn("f04.py", text)

    def test_no_failures_says_so(self):
        merged = {"files": [], "tests": [],
                  "failures": [], "totals": {"tests": 0, "failures": 0, "errors": 0, "skipped": 0,
                                             "expected_failures": 0, "unexpected_successes": 0}}
        text = run_tests.format_summary("app", merged, 2, 1, "python", Path("/runs/x"))
        self.assertIn("no failures", text)


class RunnerInterface(unittest.TestCase):
    """The suite table: the folder and the runner of every suite."""

    def test_every_suite_maps_to_its_folder(self):
        self.assertEqual(run_tests.SUITES["app"], ("qorqut-code/app/tests", "python"))
        self.assertEqual(run_tests.SUITES["system"], ("qorqut-system/tests", "python"))
        self.assertEqual(run_tests.SUITES["tools"], ("qorqut-code/tools/tests", "python"))
        self.assertEqual(run_tests.SUITES["distribution"],
                         ("qorqut-code/tools/distribution/tests", "python"))
        self.assertEqual(run_tests.SUITES["context"], ("qorqut-code/qorqut-context/tests", "python"))
        self.assertEqual(run_tests.SUITES["ci"], ("qorqut-code/tools/ci/tests", "python"))
        self.assertEqual(run_tests.SUITES["dashboard"], ("qorqut-code/dashboard/tests", "node"))

    def test_the_pattern_matches_test_files_as_discover_does(self):
        self.assertTrue(run_tests.file_name("a/test_account.py").startswith("test_account"))
        self.assertEqual(run_tests.TEST_PATTERN, "test*.py")
        self.assertEqual(run_tests.NODE_PATTERN, "*.test.js")

    def test_source_paths_come_from_test_env(self):
        spec = importlib.util.spec_from_file_location("test_env_for_runner", Path(run_tests.__file__).with_name("test_env.py"))
        test_env = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(test_env)
        with tempfile.TemporaryDirectory() as folder:
            self.assertEqual(run_tests.source_paths(folder), [str(path) for path in test_env.source_paths(folder)])

    def test_source_paths_are_strings(self):
        with patch.object(run_tests, "_test_env_source_paths", lambda root: [Path(root) / "app"]):
            self.assertEqual(run_tests.source_paths("/repo"), ["/repo/app"])


if __name__ == "__main__":
    unittest.main()
