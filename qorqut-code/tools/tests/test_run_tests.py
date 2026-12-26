"""The parallel test runner's own behaviour: sharding, change selection, arguments, merging.

``tools/run_tests.py`` spreads test files over worker processes by cached seconds, selects the
files affected by a change with a static import scan, and merges the workers' machine-readable
result files. These tests cover the pure parts of that on a tiny fake checkout; the whole
pipeline is exercised by running the runner itself.
"""
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("run_tests", Path(__file__).resolve().parents[1] / "run_tests.py")
run_tests = importlib.util.module_from_spec(spec)
spec.loader.exec_module(run_tests)


def write(path, text=""):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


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
    write(root / "services/email-engine/engine_email/__init__.py")
    write(root / "services/email-engine/engine_email/service.py")
    write(root / "services/email-engine/tests/test_service.py", "from engine_email import service\n")
    write(root / "services/email-engine/tests/test_portable_start.py", "command = ['-m', 'engine_email']\n")
    # The shared outbound source both connector families import, one host test per family, and the
    # two Telegram code modules: one the app host imports, one the Telegram suite imports.
    write(root / "qorqut-code/app/qorqut/outbound_files/__init__.py")
    write(root / "qorqut-code/app/qorqut/outbound_files/sources.py", "SOURCE_SCHEMA = {}\n")
    write(root / "qorqut-code/app/tests/test_outbound_sources.py", "from qorqut.outbound_files import sources\n")
    write(root / "qorqut-code/app/tests/whatsapp_runtime.py", "from qorqut_whatsapp import file_operations\n")
    write(root / "qorqut-code/app/tests/test_whatsapp_send_file.py", "import whatsapp_runtime\n")
    write(root / "qorqut-code/app/tests/test_telegram_host.py", "from qorqut_telegram import media_operations\n")
    # A host that loads the extension by name while it runs: no import edge reaches it.
    write(root / "qorqut-code/app/tests/test_telegram_carry_over.py",
          "import importlib\n\ndef load():\n    return importlib.import_module('qorqut_telegram')\n")
    write(root / "qorqut-code/extensions/telegram/code/qorqut_telegram/__init__.py")
    write(root / "qorqut-code/extensions/telegram/code/qorqut_telegram/media_operations.py",
          "from qorqut.outbound_files.sources import SOURCE_SCHEMA\n")
    write(root / "qorqut-code/extensions/whatsapp/code/qorqut_whatsapp/__init__.py")
    write(root / "qorqut-code/extensions/whatsapp/code/qorqut_whatsapp/file_operations.py",
          "from qorqut.outbound_files.sources import SOURCE_SCHEMA\n")
    write(root / "qorqut-code/extensions/telegram/extension.yaml", "name: telegram\n")
    write(root / "qorqut-code/extensions/telegram/plugin/skills/telegram-owner-communication/SKILL.md", "text\n")
    telegram_tests = "qorqut-code/extensions/telegram/tests/"
    write(root / (telegram_tests + "telegram_store.py"), "class StoredTelegram:\n    pass\n")
    write(root / (telegram_tests + "test_owner_input_managed.py"), "class Writer:\n    pass\n")
    write(root / (telegram_tests + "test_owner_input_terminal.py"), "from test_owner_input_managed import Writer\n")
    write(root / (telegram_tests + "test_control_pass_writes.py"), "from telegram_store import StoredTelegram\n")
    write(root / (telegram_tests + "test_media_document_source.py"), "from qorqut_telegram import media_operations\n")
    write(root / (telegram_tests + "test_signoff_acknowledge.py"), "import unittest\n")
    write(root / (telegram_tests + "test_signoff_questions.py"), "import unittest\n")
    write(root / "qorqut-code/app/tests/test_signoff_acknowledge.py", "import unittest\n")
    write(root / "qorqut-code/app/tests/test_signoff_questions.py", "import unittest\n")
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

    def test_legacy_zero_times_balance_like_unknown_files(self):
        files = [f"test_{i:03}.py" for i in range(492)]
        times = {name: 0 if i < 386 else 3.0 for i, name in enumerate(files)}
        self.assertEqual(run_tests.plan_shards(files[::-1], times, 4), [files[i::4] for i in range(4)])

    def test_estimates_prefer_selected_then_global_positive_times_then_equal_weights(self):
        files = ["a", "b", "c"]
        times = {"a": 0, "b": -1, "c": float("nan"), "x": "2.5", "y": 5.5, "z": float("inf")}
        self.assertEqual(run_tests.estimated_times(files, times), dict.fromkeys(files, 4.0))
        self.assertEqual(run_tests.estimated_times(files, dict(times, a=10, b=20)),
                         {"a": 10, "b": 20, "c": 15})
        self.assertEqual(run_tests.estimated_times(files, {"b": False, "c": 0}), dict.fromkeys(files, 1.0))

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

    def test_changed_email_test_helpers_keep_the_file_and_reach_consumers(self):
        folder = "services/email-engine/tests/"
        for helper in ("test_accounts_support", "test_gmail_fake"):
            with self.subTest(helper=helper):
                path = folder + helper + ".py"
                write(self.root / path, "import unittest\n" if helper == "test_accounts_support" else
                      "import unittest\nclass FakeSelfTest(unittest.TestCase):\n    def test_payload_shape(self): pass\n")
                write(self.root / (folder + "test_direct.py"), "from %s import fixture\n" % helper)
                write(self.root / (folder + "test_indirect.py"), "import test_direct\n")
                selection = self.select([path], ("app", "email"))
                self.assertEqual(set(selection), {path, folder + "test_direct.py", folder + "test_indirect.py"})
                self.assertEqual(selection[path], "changed test file")
                self.assertIn("imports", selection[folder + "test_indirect.py"])
                self.assertEqual(self.select([path], ("app",)), {})
        plain = folder + "test_service.py"
        self.assertEqual(list(self.select([plain], ("app", "email"))), [plain])

    def test_email_module_selects_the_engine_and_dynamic_and_importing_hosts(self):
        engine = "services/email-engine/engine_email/service.py"
        host = "qorqut-code/app/tests/"
        files = ["test_mail_engine_" + name + ".py" for name in ("arrivals", "client", "runtime", "seams", "supervisor")]
        files += ["test_fastmail_contract.py", "test_mail_package.py", "test_google_gmail_client.py",
                  "test_server_first_start.py", "test_managed_retire_contract_retired.py"]
        for filename in files:
            write(self.root / (host + filename), "command = ['-m', 'engine_email']\n")
        write(self.root / (host + "bridge.py"), "import engine_email.service\n")
        write(self.root / (host + "test_bridge.py"), "import bridge\n")
        expected = {host + name for name in files + ["test_bridge.py"]}
        email = set(run_tests.suite_files("email", self.root))
        self.assertEqual(set(self.select([engine], ("email",))), email)
        self.assertEqual(set(self.select([engine])), expected)
        selected = self.select([engine], ("app", "email", "tools", "dashboard"))
        self.assertEqual(set(selected), expected | email)
        self.assertIn("imports", selected[host + "test_bridge.py"])
        self.assertIn("imports", selected["services/email-engine/tests/test_service.py"])

    def test_removed_and_unmapped_email_changes_keep_the_broad_fallback(self):
        suites = ("app", "email", "tools", "dashboard")
        expected = {path for suite in suites for path in run_tests.suite_files(suite, self.root)}
        for path in ("engine_email/removed.py", "tests/test_removed.py", "pyproject.toml"):
            with self.subTest(path=path):
                self.assertEqual(set(self.select(["services/email-engine/" + path], suites)), expected)

    def test_old_app_import_cache_does_not_hide_email_importers(self):
        path = "qorqut-code/app/tests/test_bridge.py"
        write(self.root / path, "from engine_email import service\n")
        stat = (self.root / path).stat()
        cache = self.root / "imports.json"
        # Before email was a package root this unchanged import resolved to no files.
        write(cache, json.dumps({"format": 1, "files": {path: [stat.st_mtime_ns, stat.st_size, []]}}))
        changed = ["services/email-engine/engine_email/service.py"]
        with patch.object(run_tests, "IMPORTS_PATH", cache), patch.object(run_tests, "CACHE_HOME", self.root):
            app = run_tests.select_for_changed(changed, self.root, ["app"])
            self.assertEqual(list(app), [path])
            both = run_tests.select_for_changed(changed, self.root, ["app", "email"])
            self.assertIn(path, both)
            with patch.object(run_tests.ImportScan, "_imports_of", side_effect=AssertionError("cache miss")):
                self.assertEqual(run_tests.select_for_changed(changed, self.root, ["app", "email"]), both)

    def test_a_module_added_or_removed_after_the_cache_was_filled_reaches_its_importer(self):
        importer = "qorqut-code/app/tests/test_optional.py"
        module = "qorqut-code/app/qorqut/later.py"
        write(self.root / importer, "try:\n    from qorqut import later\nexcept ImportError:\n    later = None\n")
        cache = self.root / "imports.json"
        with patch.object(run_tests, "IMPORTS_PATH", cache), patch.object(run_tests, "CACHE_HOME", self.root):
            run_tests.ImportScan(self.root, ["app"])
            write(self.root / module)
            self.assertIn(importer, run_tests.select_for_changed([module], self.root, ["app"]))
            (self.root / module).unlink()
            self.assertNotIn(module, run_tests.ImportScan(self.root, ["app"]).edges[importer])

    def test_a_damaged_import_cache_means_a_fresh_scan(self):
        changed = ["qorqut-code/app/qorqut/store.py"]
        cache = self.root / "imports.json"
        with patch.object(run_tests, "IMPORTS_PATH", cache), patch.object(run_tests, "CACHE_HOME", self.root):
            expected = run_tests.select_for_changed(changed, self.root, ["app"], use_cache=False)
            self.assertIn("qorqut-code/app/tests/test_account.py", expected)
            run_tests.ImportScan(self.root, ["app"])
            data = json.loads(cache.read_text(encoding="utf-8"))
            data["files"] = dict.fromkeys(data["files"], 5)
            for text in ("", "{", json.dumps(data)):
                write(cache, text)
                with self.subTest(text[:20]):
                    self.assertEqual(run_tests.select_for_changed(changed, self.root, ["app"]), expected)

    def test_changed_telegram_test_helpers_keep_the_file_and_reach_consumers(self):
        folder = "qorqut-code/extensions/telegram/tests/"
        path = folder + "test_owner_input_managed.py"
        selection = self.select([path], ("app", "telegram"))
        # test_owner_input_terminal imports the fixture class from a file that is itself a test module.
        self.assertEqual(set(selection), {path, folder + "test_owner_input_terminal.py"})
        self.assertEqual(selection[path], "changed test file")
        self.assertIn("imports", selection[folder + "test_owner_input_terminal.py"])
        self.assertEqual(self.select([path], ("app",)), {})
        # telegram_store.py is a plain helper, not a test: the import graph alone reaches its users.
        helper = folder + "telegram_store.py"
        self.assertEqual(list(self.select([helper], ("app", "telegram"))),
                         [folder + "test_control_pass_writes.py"])
        self.assertIn("imports", self.select([helper], ("app", "telegram"))[folder + "test_control_pass_writes.py"])

    def test_telegram_module_selects_the_whole_suite_and_importing_hosts(self):
        path = "qorqut-code/extensions/telegram/code/qorqut_telegram/media_operations.py"
        telegram = set(run_tests.suite_files("telegram", self.root))
        host = "qorqut-code/app/tests/test_telegram_host.py"
        # A host that loads the package by name at run time has no import edge; the name list keeps it.
        loader = "qorqut-code/app/tests/test_telegram_carry_over.py"
        selected = self.select([path], ("app", "telegram"))
        self.assertEqual(set(selected), telegram | {host, loader})
        self.assertIn("telegram extension change", selected["qorqut-code/extensions/telegram/tests/"
                                                             "test_signoff_questions.py"])
        self.assertIn("telegram extension change", selected[loader])
        self.assertIn("imports", selected[host])
        self.assertEqual(set(self.select([path], ("telegram",))), telegram)
        self.assertEqual(set(self.select([path], ("app",))), {host, loader})

    def test_a_telegram_host_that_unloads_the_extension_is_still_kept(self):
        # The ninth host loads Telegram and removes it before the test ends, so sys.modules is empty at
        # the end and the app file imports nothing. The name list keeps it by file name alone.
        path = "qorqut-code/extensions/telegram/code/qorqut_telegram/media_operations.py"
        host = "qorqut-code/app/tests/test_server_first_start.py"
        self.assertIn("test_server_first_start.py", run_tests.TELEGRAM_HOST_TESTS)
        write(self.root / host, "import importlib, sys\n\ndef load():\n"
                                "    importlib.import_module('qorqut_telegram')\n"
                                "    sys.modules.pop('qorqut_telegram', None)\n")
        app = self.select([path], ("app",))
        self.assertIn(host, app)
        self.assertIn("telegram extension change", app[host])
        self.assertIn(host, self.select([path], ("app", "telegram")))
        # The same name is an email host too, so an email engine edit keeps it through the email list.
        self.assertIn(host, self.select(["services/email-engine/engine_email/service.py"], ("app",)))

    def test_the_telegram_host_list_stays_narrow(self):
        # The list is for the host that loads the package by name, not for every file whose name fits.
        write(self.root / "qorqut-code/app/tests/test_trace_reader.py", "import unittest\n")
        telegram = "qorqut-code/extensions/telegram/code/qorqut_telegram/media_operations.py"
        host = "qorqut-code/app/tests/test_telegram_host.py"
        loader = "qorqut-code/app/tests/test_telegram_carry_over.py"
        folder = "qorqut-code/extensions/telegram/tests/"
        self.assertEqual(set(self.select([telegram], ("app",))), {host, loader})
        # A Telegram test edit stays narrow: the file and its importers, no host list.
        selection = self.select([folder + "telegram_store.py"], ("app", "telegram"))
        self.assertEqual(list(selection), [folder + "test_control_pass_writes.py"])
        # Every name in the list is a host test of the app suite, and no Telegram suite file shares one.
        telegram_names = {Path(name).name for name in run_tests.suite_files("telegram", self.root)}
        self.assertFalse(set(run_tests.TELEGRAM_HOST_TESTS) & telegram_names)
        self.assertEqual(len(run_tests.TELEGRAM_HOST_TESTS), len(set(run_tests.TELEGRAM_HOST_TESTS)))

    def test_a_shared_outbound_source_change_selects_both_connector_families(self):
        selection = self.select(["qorqut-code/app/qorqut/outbound_files/sources.py"], ("app", "telegram"))
        # The import graph alone finds the WhatsApp and Telegram users; no connector rule is needed.
        self.assertEqual(sorted(selection), [
            "qorqut-code/app/tests/test_outbound_sources.py",
            "qorqut-code/app/tests/test_telegram_host.py",
            "qorqut-code/app/tests/test_whatsapp_send_file.py",
            "qorqut-code/extensions/telegram/tests/test_media_document_source.py"])
        for path in selection:
            self.assertIn("imports", selection[path])

    def test_extension_assets_keep_the_broad_fallback(self):
        suites = ("app", "telegram")
        expected = {path for suite in suites for path in run_tests.suite_files(suite, self.root)}
        for path in ("qorqut-code/extensions/telegram/extension.yaml",
                     "qorqut-code/extensions/telegram/plugin/skills/telegram-owner-communication/SKILL.md"):
            with self.subTest(path=path):
                selection = self.select([path], suites)
                self.assertEqual(set(selection), expected)
                self.assertIn("unmapped change", selection["qorqut-code/app/tests/test_plain.py"])

    def test_app_only_import_cache_still_finds_telegram_importers(self):
        cache = self.root / "imports.json"
        changed = ["qorqut-code/extensions/telegram/code/qorqut_telegram/media_operations.py"]
        host = "qorqut-code/app/tests/test_telegram_host.py"
        loader = "qorqut-code/app/tests/test_telegram_carry_over.py"
        with patch.object(run_tests, "IMPORTS_PATH", cache), patch.object(run_tests, "CACHE_HOME", self.root):
            # An app-only run scans the extension code but not the Telegram test folder, and writes its cache.
            # The importing host and the host that loads the extension by name are both kept.
            app = run_tests.select_for_changed(changed, self.root, ["app"])
            self.assertEqual(set(app), {host, loader})
            self.assertTrue(cache.is_file())
            both = run_tests.select_for_changed(changed, self.root, ["app", "telegram"])
            self.assertIn(host, both)
            self.assertIn("qorqut-code/extensions/telegram/tests/test_signoff_questions.py", both)
            self.assertEqual(run_tests.select_for_changed(changed, self.root, ["app", "telegram"]), both)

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

    def test_prompt_markdown_selects_the_same_role_tests_as_other_defaults(self):
        role = "qorqut-code/app/tests/test_ordubashy_role_text.py"
        write(self.root / role)
        expected = [role, "qorqut-code/app/tests/test_skill_gate.py"]
        for relative in ("operations/runtime-instructions/messages/ordubashy-core.md",
                         "roles/imported-roles/native/roles/global-worker/BRIEF.md",
                         "operations/source-instructions/host/app/qorqut/agentic/assets/role-workflow.md",
                         "operations/tool-instructions/index.json"):
            with self.subTest(relative=relative):
                path = run_tests.AGENTIC_DEFAULTS + relative
                self.assertEqual(list(self.select([path])), expected)
                self.assertEqual(list(self.select(["README.md", path], ("app", "tools", "dashboard"))), expected)
                self.assertEqual(self.select([path], ("dashboard",)), {})

    def test_documentation_only_changes_select_nothing(self):
        self.assertEqual(self.select(["README.md", "qorqut-code/docs/guide.md",
                                      "qorqut-code/dashboard/docs/example.txt",
                                      "qorqut-code/tools/distribution/RUNTIME-CONTENTS.md"],
                                     ("app", "tools", "dashboard")), {})

    def test_unlisted_markdown_and_docs_directories_keep_coverage(self):
        for path in ("qorqut-code/app/qorqut/background/README.md", "other/docs/input.txt"):
            with self.subTest(path=path):
                self.assertEqual(list(self.select([path])), sorted(run_tests.suite_files("app", self.root)))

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


class InterpreterSelection(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name)
        self.venv = self.home / ".cache/qorqut-tests/venv"
        for setting in (patch.object(Path, "home", return_value=self.home),
                        patch.object(run_tests.sys, "executable", "unrelated-launcher"),
                        patch.dict(run_tests.os.environ, QORQUT_TEST_PYTHON="")):
            setting.start()
            self.addCleanup(setting.stop)

    def test_simulated_windows_worker(self):
        python = self.venv / "Scripts/python.exe"
        write(python)
        with patch.object(run_tests._test_env, "os") as platform:
            platform.name = "nt"
            selected = run_tests.resolve_python(run_tests.parse_args([]))
        self.assertEqual(run_tests.worker_command(selected, False, Path("plan.json"))[:2],
                         [str(python), "-s"])

    def test_posix_venv(self):
        python = self.venv / "bin/python"
        write(python)
        with patch.object(run_tests._test_env, "os") as platform:
            platform.name = "posix"
            self.assertEqual(run_tests.resolve_python(run_tests.parse_args([])), str(python))

    def test_overrides_take_priority_over_venv(self):
        write(self.venv / "Scripts/python.exe")
        write(self.venv / "bin/python")
        with patch.dict(run_tests.os.environ, QORQUT_TEST_PYTHON="env-python"):
            self.assertEqual(run_tests.resolve_python(run_tests.parse_args([])), "env-python")
            args = run_tests.parse_args(["--python", "cli-python"])
            self.assertEqual(run_tests.resolve_python(args), "cli-python")

    def test_missing_venv_uses_launcher(self):
        self.assertEqual(run_tests.resolve_python(run_tests.parse_args([])), "unrelated-launcher")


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
        with self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
            run_tests.parse_args(["--suite", "app", "--require-browser"])

    def test_modes(self):
        self.assertTrue(run_tests.parse_args(["--per-file"]).per_file)
        self.assertTrue(run_tests.parse_args(["--serial"]).serial)
        self.assertTrue(run_tests.parse_args(["--no-cache"]).no_cache)


class EmptySuites(unittest.TestCase):
    """A whole suite without a test file must not pass."""

    def run_main(self, *args, files=()):
        out, err = io.StringIO(), io.StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in files:
                write(root / name)
            with (patch.object(run_tests, "REPO_ROOT", root), patch.object(run_tests, "RUNS_DIR", root / "runs"),
                  patch.object(run_tests, "git_changed_paths", return_value=["README.md"]),
                  redirect_stdout(out), redirect_stderr(err)):
                return run_tests.main(["--local", *args]), out.getvalue(), err.getvalue()

    def test_an_empty_or_missing_suite_folder_fails_and_is_named(self):
        folder = "qorqut-code/tools/distribution/tests"
        line = "run_tests: suite distribution has no test file in %s\n" % folder
        for files in ([folder + "/helper.py"], []):
            with self.subTest(files):
                self.assertEqual(self.run_main("--suite", "distribution", files=files), (1, "", line))

    def test_all_needs_a_file_in_every_suite(self):
        files = [folder + ("/a.test.js" if kind == "node" else "/test_a.py")
                 for name, (folder, kind) in run_tests.SUITES.items() if name != "email"]
        self.assertEqual(self.run_main("--suite", "all", files=files),
                         (1, "", "run_tests: suite email has no test file in services/email-engine/tests\n"))

    def test_a_pattern_or_a_change_without_a_match_still_passes(self):
        files = ["qorqut-system/tests/test_a.py"]
        for mode in (("-k", "nothing"), ("--changed",)):
            with self.subTest(mode):
                self.assertEqual(self.run_main("--suite", "system", *mode, files=files),
                                 (0, "no test files selected; nothing to run\n", ""))

    def test_a_required_browser_needs_a_dashboard_file(self):
        status, _, err = self.run_main("--suite", "dashboard", "--require-browser", "-k", "nothing",
                                       files=["qorqut-code/dashboard/tests/a.test.js"])
        self.assertEqual(status, 1)
        self.assertIn("no dashboard test file selected", err)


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
        self.assertEqual(merged["totals"]["tests"], 0)
        self.assertEqual(merged["files"], [])
        self.assertEqual(merged["tests"], [])
        self.assertFalse(merged["ok"])
        self.assertEqual(len(merged["failures"]), 2)
        self.assertTrue(all("exited without a result file" in record["detail"]
                            for record in merged["failures"]))

    def test_a_worker_that_missed_files_errors_only_those(self):
        partial = worker_result("app-1", [
            {"file": "a.py", "seconds": 1.0, "tests": 1, "failures": 0, "errors": 0, "skipped": 0,
             "expected_failures": 0, "unexpected_successes": 0}], [])
        merged = run_tests.merge_results({"app-1": partial}, {"app-1": ["a.py", "b.py"]})
        self.assertEqual(merged["totals"]["errors"], 1)
        self.assertEqual(merged["totals"]["tests"], 1)
        self.assertEqual(merged["files"], partial["files"])
        self.assertFalse(merged["ok"])
        self.assertEqual(merged["failures"][0]["id"], "b.py")

    def test_legacy_rows_without_file_names_need_a_complete_worker(self):
        files = [{"file": name, "seconds": 0.5, "tests": 1, "failures": 0, "errors": 0,
                  "skipped": 0, "expected_failures": 0, "unexpected_successes": 0}
                 for name in ("a.py", "b.py")]
        rows = [{"id": "a.Sample.test_run", "outcome": "passed", "seconds": 0.5, "detail": None}] * 2
        plan = {"app-1": ["a.py", "b.py"]}
        complete = run_tests.merge_results({"app-1": worker_result("app-1", files, rows)}, plan)
        self.assertTrue(complete["ok"])
        self.assertEqual(complete["tests"], rows)
        self.assertEqual(complete["passed"], 2)
        partial = run_tests.merge_results({"app-1": worker_result("app-1", files[1:], rows)}, plan)
        self.assertEqual(partial["tests"], [])  # Only the reported file totals can be attributed.
        self.assertEqual(partial["totals"]["tests"], 1)
        self.assertEqual(partial["passed"], 1)
        self.assertEqual(partial["totals"]["errors"], 1)
        self.assertEqual(partial["failures"][0]["id"], "a.py")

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

    def test_first_failure_wins_and_later_errors_stay_in_the_log(self):
        class Sample(unittest.TestCase):
            def test_mixed(self):
                with self.subTest(index=1):
                    self.fail("original failure")
                with self.subTest(index=2):
                    raise ValueError("second error")
                with self.subTest(index=3):
                    self.skipTest("last skip")

            def tearDown(self):
                raise RuntimeError("cleanup failed")

        stream = io.StringIO()
        sample = Sample("test_mixed")
        result = unittest.TextTestRunner(stream=stream, resultclass=run_tests.RecordingResult).run(sample)
        self.assertFalse(result.wasSuccessful())
        self.assertEqual(result.testsRun, 1)
        record, = result.records
        self.assertEqual((record["id"], record["outcome"], record["detail"]),
                         (sample.id(), "failed", "AssertionError: original failure"))
        self.assertIn("ValueError: second error", stream.getvalue())
        self.assertIn("RuntimeError: cleanup failed", stream.getvalue())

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


@contextmanager
def runner_cli(suite, files, mode=(), *, ascii_locale=False, times=None):
    """Run the real command against a disposable suite, with a private home and timing cache."""
    with tempfile.TemporaryDirectory() as home:
        tools = Path(home) / "qorqut-code/tools"
        tools.mkdir(parents=True)
        if times is not None:
            write(Path(home) / ".cache/qorqut-tests/times.json", json.dumps({"format": 1, "files": times}))
        for name, source in files.items():
            write(Path(home) / run_tests.SUITES[suite][0] / name, source)
        for name in ("run_tests.py", "test_env.py"):
            shutil.copyfile(run_tests.TOOLS_DIR / name, tools / name)
        guard = Path(home) / run_tests.CLIENT_GUARD
        guard.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(run_tests.REPO_ROOT / run_tests.CLIENT_GUARD, guard)
        command = [sys.executable, "-B", str(tools / "run_tests.py"), "--local", "--python",
                   sys.executable, "--suite", suite, "--no-cache", *mode]
        env = dict(os.environ, HOME=home, USERPROFILE=home, PYTHONUTF8="1")
        if ascii_locale:
            env.update(LC_ALL="C", LANG="C", PYTHONUTF8="0", PYTHONCOERCECLOCALE="0",
                       PYTHONIOENCODING="ascii")
        completed = subprocess.run(command, cwd=home, env=env, capture_output=True,
                                   encoding=None if ascii_locale else "utf-8", timeout=30)
        directory, = (Path(home) / ".cache/qorqut-tests/runs").iterdir()
        yield completed, directory


class ClientStarts(unittest.TestCase):
    """A file that tried to start a Claude or Codex client fails; asking for the version does not."""

    def test_only_a_call_beyond_the_version_fails_the_file(self):
        def calling(*words, at_import=False):
            call = "subprocess.run(%r, capture_output=True)" % (list(words),)
            body = "pass" if at_import else call
            return ("import subprocess, unittest\n%s\nclass Sample(unittest.TestCase):\n    def test_call(self):\n"
                    "        %s\n" % (call if at_import else "", body))

        files = {"test_asks.py": calling("claude", "--version"),
                 "test_imports.py": calling("codex", "exec", "hidden-argument", at_import=True),
                 "test_starts.py": calling("claude", "-p", "hidden-argument\nsecond line"),
                 "test_then.py": calling("codex", "--version")}
        with runner_cli("tools", files, ("--serial",)) as (run, directory):
            self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
            self.assertIn("4 files, 4 tests\n  passed 4, failed 2, errors 0", run.stdout)
            result = json.loads((directory / "result-tools-1.json").read_text(encoding="utf-8"))
            failed = {Path(row["file"]).name: row["detail"] for row in result["tests"] if row["outcome"] == "failed"}
            self.assertEqual(sorted(failed), ["test_imports.py", "test_starts.py"])
            self.assertIn("tried to start codex", failed["test_imports.py"])
            self.assertIn("tried to start claude", failed["test_starts.py"])
            self.assertIn("test_starts (client start)", run.stdout)
            self.assertNotIn("hidden-argument", run.stdout + json.dumps(result))


class TimingCache(unittest.TestCase):
    folder = "qorqut-code/tools/tests/"
    control = """import time, unittest
class Sample(unittest.TestCase):
    def test_run(self):
        time.sleep(0.005)
"""

    def test_bad_entries_leave_good_neighbours_intact(self):
        invalid = [True, False, None, [], {}, 0, -2, "bad", "0", "-0.2", "NaN", "inf", "1e99999",
                   float("nan"), float("-inf"), 10**400]
        times = {str(i): value for i, value in enumerate(invalid)}
        times.update(a=3, b="2.5")
        with tempfile.TemporaryDirectory() as home:
            path = Path(home) / "times.json"
            write(path, json.dumps({"format": 1, "files": times}))
            with patch.object(run_tests, "TIMES_PATH", path):
                self.assertEqual(run_tests.load_times(), {"a": 3.0, "b": 2.5})

    def test_invalid_measurements_leave_test_results_and_worker_payload_intact(self):
        bad = [0, -0.1, True, None, "bad", 10**400, float("inf")]
        files = [{"file": str(i), "tests": 1, "seconds": seconds, "failures": 0, "errors": 0,
                  "skipped": 0, "expected_failures": 0, "unexpected_successes": 0}
                 for i, seconds in enumerate(bad)]
        rows = [{"file": row["file"], "outcome": "passed"} for row in files]
        result = worker_result("app-1", files, rows)
        merged = run_tests.merge_results({"app-1": result}, {"app-1": [row["file"] for row in files]})
        self.assertTrue(merged["ok"])
        self.assertEqual(merged["passed"], len(bad))
        self.assertEqual([row["seconds"] for row in files], bad)
        self.assertEqual(merged["timings"], {})

    def test_import_failures_then_restored_dependency(self):
        files = {f"test_{i:03}.py": "import restored_dependency\n" + self.control for i in range(200)}
        known = self.folder + "test_000.py"
        mode = ("--jobs", "4")
        with runner_cli("tools", files, mode, times={known: "3.75"}) as (run, directory):
            self.assertEqual(run.returncode, 1)
            self.assertIn("200 files, 200 tests\n  passed 0, failed 0, errors 200", run.stdout)
            saved = json.loads((directory.parents[1] / "times.json").read_text())["files"]
            self.assertEqual(saved, {known: 3.75})
        files["restored_dependency.py"] = ""
        with runner_cli("tools", files, mode, times=saved) as (run, directory):
            self.assertEqual(run.returncode, 0, run.stdout)
            self.assertIn("200 files, 200 tests\n  passed 200, failed 0, errors 0", run.stdout)
            plans = [json.loads(path.read_text())["files"] for path in directory.glob("plan-*.json")]
            self.assertEqual([len(group) for group in plans], [50] * 4)
            updated = json.loads((directory.parents[1] / "times.json").read_text())["files"]
            self.assertEqual(len(updated), 200)
            self.assertTrue(all(seconds > 0 for seconds in updated.values()))

    def test_mixed_worker_updates_only_files_with_successful_work(self):
        expected = self.control.replace("    def test_", "    @unittest.expectedFailure\n    def test_")
        files = {
            "pass": self.control, "expected": expected + '        self.fail("known")\n',
            "partial_skip": self.control + """class Other(unittest.TestCase):
    @classmethod
    def setUpClass(cls): raise unittest.SkipTest("unavailable")
    def test_skipped(self): pass
""",
            "skipped": self.control + '        self.skipTest("unavailable")\n',
            "empty": "", "unexpected": expected, "import": 'raise ValueError("load failed")\n',
            "failure": self.control + '        self.fail("broken")\n',
            "fixture": self.control + 'def tearDownModule(): raise RuntimeError("cleanup failed")\n',
        }
        modules = {f"test_{key}.py": source for key, source in files.items()}
        prior = {self.folder + name: 3.75 for name in modules}
        with runner_cli("tools", modules, ("--serial",), times=prior) as (run, directory):
            self.assertEqual(run.returncode, 1, run.stdout)
            saved = json.loads((directory.parents[1] / "times.json").read_text())["files"]
            result = json.loads((directory / "result-tools-1.json").read_text())
            self.assertEqual(len(result["files"]), len(modules))
            for row in result["files"]:
                if Path(row["file"]).name in ("test_pass.py", "test_expected.py", "test_partial_skip.py"):
                    self.assertGreater(row["seconds"], 0)
                    prior[row["file"]] = row["seconds"]
            self.assertEqual(saved, prior)

    def test_partial_result_and_worker_errors_have_different_scope(self):
        record = {"file": "a", "tests": 1, "seconds": 2.5, "failures": 0, "errors": 0, "skipped": 0,
                  "expected_failures": 0, "unexpected_successes": 0}
        rows = [{"file": name, "outcome": "passed"} for name in ("a", "b")]
        result = worker_result("app-1", [record], rows)
        for ok, code, expected in [(True, 0, {"a": 2.5}), (True, 18, {}), (False, 0, {})]:
            with self.subTest(ok=ok, code=code):
                result["ok"] = ok
                merged = run_tests.merge_results({"app-1": result}, {"app-1": ["a", "b"]}, {"app-1": code})
                self.assertEqual(merged["tests"], rows[:1])
                self.assertEqual(merged["timings"], expected)

    def test_missing_failure_summary_needs_matching_original_counts_and_attribution(self):
        clean = {"file": "a", "tests": 1, "seconds": 2.5, "failures": 0, "errors": 0, "skipped": 0,
                 "expected_failures": 0, "unexpected_successes": 0}
        for name, count, expected in [("b", 1, {"a": 2.5}), ("b", 0, {}), ("other", 1, {}), (None, 1, {})]:
            with self.subTest(name=name, count=count):
                rows = [{"file": "a", "outcome": "passed"}, {"file": name, "outcome": "failed"}]
                result = worker_result("app-1", [clean], rows)
                result.update(ok=False, totals={"tests": 2, "failures": count, "errors": 0,
                                                "skipped": 0, "expected_failures": 0, "unexpected_successes": 0})
                merged = run_tests.merge_results({"app-1": result}, {"app-1": ["a", "b"]}, {"app-1": 0})
                self.assertEqual(merged["timings"], expected)
                self.assertEqual(merged["tests"], rows[:1])
                self.assertEqual(merged["totals"]["errors"], 1)
                self.assertEqual(merged["totals"]["failures"], 0)


class Utf8CLI(unittest.TestCase):
    def check_output(self, suite, files, title, detail, status):
        for mode in ((), ("--installed",)):
            with self.subTest(mode=mode, status=status), runner_cli(
                    suite, files, mode, ascii_locale=True) as (run, directory):
                self.assertEqual(run.returncode, status, run.stderr)
                self.assertEqual((directory / "summary.txt").read_bytes(), run.stdout)
                self.assertIn(f"passed {1 - status}, failed {status}, errors 0".encode(), run.stdout)
                log, = directory.glob("worker-*.log")
                contents = log.read_bytes()
                self.assertIn(title.encode("utf-8"), contents)
                if status:
                    for value in (title, detail):
                        self.assertIn(value.encode("utf-8"), contents)
                        self.assertIn(value.encode("utf-8"), run.stdout)

    def test_python_under_ascii_locale(self):
        for status, body in enumerate(("pass", "self.fail('Ýalňyş — café 世界')")):
            source = f"""import unittest
class Sample(unittest.TestCase):
    def test_ş(self):
        print(self._testMethodName)
        {body}
"""
            self.check_output("tools", {"test_text.py": source}, "test_ş", "Ýalňyş — café 世界", status)

    @unittest.skipUnless(shutil.which("node"), "Node is required for real TAP output")
    def test_node_under_ascii_locale(self):
        for status, body in enumerate(("", "throw Error('échec — 世界')")):
            js = f"require('node:test')('Şäher — café 世界', () => {{ {body} }})"
            self.check_output("dashboard", {"text.test.js": js}, "Şäher — café 世界", "échec — 世界", status)


class PythonWorkerCLI(unittest.TestCase):
    """Exercise the real command, worker protocol and log on disposable test modules."""

    modes = (("--serial",), ("--jobs", "2"), ("--per-file",))
    control = """import unittest
class Sample(unittest.TestCase):
    def test_run(self): pass
"""
    teardown = control + """    @classmethod
    def tearDownClass(cls): raise RuntimeError("class cleanup")
"""
    pass_a = ("test_a.Sample.test_run", "passed", None)
    pass_z = ("test_z.Sample.test_run", "passed", None)

    def check_run(self, mode, modules, code, summary):
        """Return per-file (tests, failures, errors, skips), test records and raw logs."""
        with runner_cli("tools", {name + ".py": source for name, source in modules.items()}, mode) as run:
            completed, directory = run
            self.assertEqual(completed.returncode, code, completed.stdout + completed.stderr)
            self.assertIn("suite tools: %d files, %s" % (len(modules), summary), completed.stdout)
            if code:
                self.assertNotIn("no failures", completed.stdout)
            self.assertEqual((directory / "summary.txt").read_text(encoding="utf-8"), completed.stdout)
            plans = list(directory.glob("plan-*.json"))
            self.assertEqual(len(plans), 1 if mode == ("--serial",) else 2)
            files, records, logs = {}, [], []
            for path in plans:
                plan = json.loads(path.read_text(encoding="utf-8"))
                worker = plan["worker"]
                result = json.loads((directory / f"result-{worker}.json").read_text(encoding="utf-8"))
                log = (directory / f"worker-{worker}.log").read_text(encoding="utf-8")
                logs.append(log)
                self.assertEqual([row["file"] for row in result["files"]], plan["files"])
                totals = result["totals"]
                self.assertIn("Ran %d test" % totals["tests"], log)
                for key in ("tests", "failures", "errors", "skipped", "expected_failures",
                            "unexpected_successes"):
                    self.assertEqual(totals[key], sum(row[key] for row in result["files"]))
                self.assertIs(result["ok"], not log.splitlines()[-1].startswith("FAILED"))
                if any(totals[key] for key in ("failures", "errors", "unexpected_successes")):
                    self.assertFalse(result["ok"])
                for row in result["files"]:
                    name = Path(row["file"]).name
                    files[name] = (row["tests"], row["failures"], row["errors"], row["skipped"])
                for row in result["tests"]:
                    records.append((row["id"], row["outcome"], row["detail"]))
                    if row["detail"]:
                        self.assertIn(row["id"], completed.stdout)
                        self.assertIn(row["detail"], completed.stdout)
                        self.assertIn(row["detail"], log)
            return files, records, "".join(logs)

    def test_abort_discards_progress_from_a_worker_without_a_result(self):
        abort = self.control.replace("pass\n", "__import__('os')._exit(17)\n")
        files = {"test_a.py": self.control, "test_z.py": abort}
        for mode in self.modes:
            with self.subTest(mode=mode), runner_cli("tools", files, mode) as (run, directory):
                done = 0 if mode == ("--serial",) else 1
                self.assertEqual(run.returncode, 1)
                self.assertEqual(len(list(directory.glob("result-*.json"))), done)
                self.assertIn(f"suite tools: {done} files, {done} tests\n"
                              f"  passed {done}, failed 0, errors {2 - done}, skipped 0", run.stdout)
                self.assertIn("test_z.py", run.stdout)
                self.assertIn("17", run.stderr)
                self.assertIn(f"{done}/2 files, {done} tests, 0 failed, {2 - done} errors", run.stderr)
                self.assertNotIn(f"{done + 1}/2 files", run.stderr)
                self.assertNotIn("2/2 files", run.stderr)

    def test_late_exit_keeps_results_and_adds_only_a_worker_error(self):
        late = self.control + "import atexit, os\natexit.register(os._exit, 18)\n"
        for mode in self.modes:
            files = {"test_a.py": self.control, "test_z.py": late}
            with self.subTest(mode=mode), runner_cli("tools", files, mode) as (run, directory):
                self.assertEqual(run.returncode, 1)
                self.assertIn("suite tools: 2 files, 2 tests\n  passed 2, failed 0, errors 1", run.stdout)
                self.assertRegex(run.stdout, r"worker tools-\d .*18")
                self.assertIn("2/2 files, 2 tests, 0 failed, 1 errors", run.stderr)
                records = [row for path in directory.glob("result-*.json")
                           for row in json.loads(path.read_text(encoding="utf-8"))["tests"]]
                self.assertCountEqual([(row["id"], row["outcome"], row["detail"]) for row in records],
                                      [self.pass_a, self.pass_z])

    def test_missing_file_with_the_same_test_id_keeps_only_the_reported_occurrence(self):
        omit = """from test_a import Sample
import atexit, json, sys
from pathlib import Path
@atexit.register
def omit_first_file():
    path = Path(sys.argv[-1]).with_name('result-tools-1.json')  # beside the plan: HOME is the worker's own
    data = json.loads(path.read_text())
    data['files'].pop(0)
    path.write_text(json.dumps(data))
"""
        with runner_cli("tools", {"test_a.py": self.control, "test_z.py": omit}, ("--serial",)) as run:
            completed, directory = run
            self.assertEqual(completed.returncode, 1)
            self.assertIn("suite tools: 1 files, 1 tests\n  passed 1, failed 0, errors 1", completed.stdout)
            self.assertIn("test_a.py", completed.stdout)
            self.assertNotIn("2/2 files", completed.stderr)
            result = json.loads((directory / "result-tools-1.json").read_text(encoding="utf-8"))
            self.assertEqual([row["id"] for row in result["tests"]], [self.pass_a[0]] * 2)
            names = ["qorqut-code/tools/tests/test_a.py", "qorqut-code/tools/tests/test_z.py"]
            self.assertEqual([row["file"] for row in result["tests"]], names)
            merged = run_tests.merge_results({"tools-1": result}, {"tools-1": names})
            self.assertEqual(merged["tests"], [result["tests"][1]])

    def test_final_class_teardown(self):
        for mode in self.modes:
            with self.subTest(mode=mode):
                files, records, _ = self.check_run(
                    mode, {"test_a": self.control, "test_z": self.teardown}, 1,
                    "2 tests\n  passed 2, failed 0, errors 1, skipped 0")
                self.assertEqual(files, {"test_a.py": (1, 0, 0, 0), "test_z.py": (1, 0, 1, 0)})
                error = ("tearDownClass (test_z.Sample)", "error", "RuntimeError: class cleanup")
                self.assertCountEqual(records, [self.pass_a, self.pass_z, error])

    def test_subtest_failure_then_skip(self):
        mixed = """import unittest
class Sample(unittest.TestCase):
    def test_run(self):
        with self.subTest(i=1): self.fail("first assertion")
        with self.subTest(i=2): self.skipTest("later skip")
"""
        for mode in self.modes:
            with self.subTest(mode=mode):
                files, records, _ = self.check_run(
                    mode, {"test_a": self.control, "test_z": mixed}, 1,
                    "2 tests\n  passed 1, failed 1, errors 0, skipped 0")
                self.assertEqual(files, {"test_a.py": (1, 0, 0, 0), "test_z.py": (1, 1, 0, 0)})
                failure = ("test_z.Sample.test_run", "failed", "AssertionError: first assertion")
                self.assertCountEqual(records, [self.pass_a, failure])

    def test_clean_control(self):
        for mode in self.modes:
            with self.subTest(mode=mode):
                files, records, _ = self.check_run(
                    mode, {"test_a": self.control, "test_z": self.control}, 0,
                    "2 tests\n  passed 2, failed 0, errors 0, skipped 0")
                self.assertEqual(files, {"test_a.py": (1, 0, 0, 0), "test_z.py": (1, 0, 0, 0)})
                self.assertCountEqual(records, [self.pass_a, self.pass_z])

    def test_class_and_module_teardown_belong_to_the_finished_file(self):
        first = self.teardown + 'def tearDownModule(): raise ValueError("module cleanup")\n'
        files, records, _ = self.check_run(
            ("--serial",), {"test_a": first, "test_z": self.control}, 1,
            "2 tests\n  passed 2, failed 0, errors 2, skipped 0")
        self.assertEqual(files, {"test_a.py": (1, 0, 2, 0), "test_z.py": (1, 0, 0, 0)})
        self.assertCountEqual(records, [
            self.pass_a, self.pass_z,
            ("tearDownClass (test_a.Sample)", "error", "RuntimeError: class cleanup"),
            ("tearDownModule (test_a)", "error", "ValueError: module cleanup")])

    def test_unsuccessful_worker_fails_the_command_even_with_clean_counts(self):
        # Force a disagreement to exercise wasSuccessful() independently of any counters.
        first = self.control + """    def run(self, result):
        super().run(result)
        result.wasSuccessful = lambda: False
        return result
"""
        files, records, log = self.check_run(
            ("--jobs", "2"), {"test_a": first, "test_z": self.control}, 1,
            "2 tests\n  passed 2, failed 0, errors 0, skipped 0")
        self.assertEqual(files, {"test_a.py": (1, 0, 0, 0), "test_z.py": (1, 0, 0, 0)})
        self.assertCountEqual(records, [self.pass_a, self.pass_z])
        self.assertEqual(log.count("FAILED"), 1)

    def test_reexported_class_shares_fixtures_only_within_a_worker(self):
        first = self.teardown + """    @classmethod
    def setUpClass(cls): print("class started")
def setUpModule(): print("module started")
def tearDownModule(): raise ValueError("module cleanup")
"""
        errors = [("tearDownClass (test_a.Sample)", "error", "RuntimeError: class cleanup"),
                  ("tearDownModule (test_a)", "error", "ValueError: module cleanup")]
        for mode, workers in [(("--serial",), 1), (("--per-file",), 2)]:
            with self.subTest(mode=mode):
                files, records, log = self.check_run(
                    mode, {"test_a": first, "test_z": "from test_a import Sample\n"}, 1,
                    "2 tests\n  passed 2, failed 0, errors %d, skipped 0" % (2 * workers))
                self.assertEqual(log.count("class started"), workers)
                self.assertEqual(log.count("module started"), workers)
                self.assertEqual(files, {"test_a.py": (1, 0, 0 if workers == 1 else 2, 0),
                                         "test_z.py": (1, 0, 2, 0)})
                self.assertCountEqual(records, [self.pass_a, self.pass_a] + errors * workers)

    def test_shared_module_teardown_belongs_to_last_participant_before_empty_file(self):
        # Sample, Second, then the imported Sample again share one module across two files.
        first = self.control + """class Second(unittest.TestCase):
    def test_other(self): pass
def setUpModule(): print("module started")
def tearDownModule(): raise ValueError("module cleanup")
"""
        files, records, log = self.check_run(
            ("--serial",), {"test_a": first, "test_b": "from test_a import Sample\n",
                            "test_y": "", "test_z": self.control}, 1,
            "4 tests\n  passed 4, failed 0, errors 1, skipped 0")
        self.assertEqual(log.count("module started"), 1)
        self.assertEqual(files, {"test_a.py": (2, 0, 0, 0), "test_b.py": (1, 0, 1, 0),
                                 "test_y.py": (0, 0, 0, 0), "test_z.py": (1, 0, 0, 0)})
        self.assertCountEqual(records, [
            self.pass_a, ("test_a.Second.test_other", "passed", None), self.pass_a, self.pass_z,
            ("tearDownModule (test_a)", "error", "ValueError: module cleanup")])

    def test_skipped_and_failed_setup_do_not_add_tests(self):
        first = self.control + 'def setUpModule(): raise unittest.SkipTest("unavailable")\n'
        last = self.control + '    @classmethod\n    def setUpClass(cls): raise RuntimeError("bad setup")\n'
        files, records, _ = self.check_run(
            ("--serial",), {"test_a": first, "test_z": last}, 1,
            "0 tests\n  passed 0, failed 0, errors 1, skipped 1")
        self.assertEqual(files, {"test_a.py": (0, 0, 0, 1), "test_z.py": (0, 0, 1, 0)})
        self.assertCountEqual(records, [("setUpModule (test_a)", "skipped", None),
                                        ("setUpClass (test_z.Sample)", "error", "RuntimeError: bad setup")])

    def test_skips_and_expected_failures_are_distinct_from_unexpected_success(self):
        first = self.control + """    @unittest.skip("unavailable")
    def test_skipped(self): pass
    @unittest.expectedFailure
    def test_known(self): self.fail("known")
"""
        last = self.control + """    @unittest.expectedFailure
    def test_unexpected(self): pass
"""
        files, records, _ = self.check_run(
            ("--jobs", "2"), {"test_a": first, "test_z": last}, 1,
            "5 tests\n  passed 2, failed 0, errors 0, skipped 1, expected failures 1, unexpected successes 1")
        self.assertEqual(files, {"test_a.py": (3, 0, 0, 1), "test_z.py": (2, 0, 0, 0)})
        self.assertCountEqual(records, [
            self.pass_a, self.pass_z, ("test_a.Sample.test_skipped", "skipped", None),
            ("test_a.Sample.test_known", "expected_failure", None),
            ("test_z.Sample.test_unexpected", "unexpected_success", None)])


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

    def test_only_counts_after_the_top_level_plan_supply_totals(self):
        counts = "# tests 1\n# pass 1\n# fail 0\n# cancelled 0\n# skipped 0\n# todo 0\n"
        start = "TAP version 13\n# pass through marker\n# tests 42\n" + counts + "ok 1 - test\n1..1\n"
        self.assertIsNone(self.parse(start + counts).problem())
        for line in counts.splitlines(keepends=True):
            with self.subTest(line=line):
                self.assertIsNotNone(self.parse(start + counts.replace(line, "")).problem())

    def test_nested_points_need_a_matching_plan_before_their_parent(self):
        child = "    ok 1 - leaf\n    1..1\n"
        parent = ("ok 1 - parent\n1..1\n# tests 2\n# pass 2\n# fail 0\n"
                  "# cancelled 0\n# skipped 0\n# todo 0\n")
        self.assertIsNone(self.parse(child + parent).problem())
        for broken in ("", "    1..2\n", "    1..0\n", "    1..x\n", "    2..1\n",
                       "    1..1\n    1..1\n", "    Bail out!\n    1..1\n"):
            with self.subTest(plan=broken):
                self.assertIsNotNone(self.parse(child.replace("    1..1\n", broken) + parent).problem())
        for broken in (child.replace("ok 1", "ok 2"), child.replace("ok 1", "ok"),
                       "    1..1\n    ok 1 - leaf\n", "        ok 1 - leaf\n        1..1\n"):
            with self.subTest(child=broken):
                self.assertIsNotNone(self.parse(broken + parent).problem())


class DashboardReporting(unittest.TestCase):
    passing = ("TAP version 13\nok 1 - control\n1..1\n# tests 1\n# suites 0\n# pass 1\n"
               "# fail 0\n# cancelled 0\n# skipped 0\n# todo 0\n# duration_ms 1.0\n")

    def scripted(self, *groups, expected_status=1, options=()):
        """Use real children that can exit abruptly or write TAP impossible for a healthy Node."""
        children = iter(groups)
        popen = subprocess.Popen

        def start(command, **kwargs):
            tap, code = next(children)
            chunks = (tap.encode("utf-8"),) if isinstance(tap, str) else tap
            script = f"import os\nfor chunk in {chunks!r}: os.write(1, chunk)\nos._exit({code})"
            return popen([sys.executable, "-I", "-B", "-c", script], **kwargs)

        out, progress = io.StringIO(), io.StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for i in range(len(groups)):
                write(root / "qorqut-code/dashboard/tests" / f"case{i}.test.js")
            with (patch.object(run_tests, "REPO_ROOT", root), patch.object(run_tests, "RUNS_DIR", root / "runs"),
                  patch.object(shutil, "which", return_value="node"), patch.object(subprocess, "Popen", start),
                  redirect_stdout(out), redirect_stderr(progress)):
                mode = "--serial" if len(groups) == 1 else "--per-file"
                status = run_tests.main(["--local", "--python", sys.executable, "--no-cache",
                                         "--suite", "dashboard", "--jobs", "1", mode, *options])
            directory, = (root / "runs").iterdir()
            summary = (directory / "summary.txt").read_text(encoding="utf-8")
            self.assertEqual(summary, out.getvalue())
            for i, (tap, _) in enumerate(groups, 1):
                log = (directory / f"worker-dashboard-{i}.log").read_text(encoding="utf-8")
                data = tap.encode("utf-8") if isinstance(tap, str) else b"".join(tap)
                self.assertEqual(log, data.decode("utf-8", errors="backslashreplace"))
                raw = directory / f"worker-dashboard-{i}.raw"
                if log.encode("utf-8") != data:
                    self.assertEqual(raw.read_bytes(), data)
                else:
                    self.assertFalse(raw.exists())
            self.assertEqual(status, expected_status, summary)
            self.assertNotIn("passed -", summary)
            return summary, progress.getvalue()

    def test_required_browser_outcomes_are_separate_from_case_failures(self):
        def tap(point, passed, failed, skipped):
            return ("TAP version 13\n%s\n1..1\n# tests 1\n# suites 0\n# pass %d\n# fail %d\n"
                    "# cancelled 0\n# skipped %d\n# todo 0\n" % (point, passed, failed, skipped))
        silent = tap("ok 1 - page # SKIP", 0, 0, 1)
        named = tap("ok 1 - page # SKIP No local Chrome", 0, 0, 1)
        other = tap("ok 1 - old version # SKIP the version before is not here", 0, 0, 1)
        failing = tap("not ok 1 - page", 0, 1, 0)
        missing = ["command-line Chrome is missing"]
        met, not_met = "browser requirement met", "browser requirement NOT met"
        for output, code, problems, strict, status, skips, verdict in (
                (silent, 0, [], False, 0, 1, None),
                (silent, 0, [], True, 1, 1, not_met),
                (named, 0, [], True, 1, 1, not_met),
                (other, 0, [], True, 0, 0, met),
                (self.passing, 0, [], True, 0, 0, met),
                (self.passing, 0, missing, True, 1, 0, not_met),
                (failing, 1, [], True, 1, 0, met),
                (failing, 1, missing, True, 1, 0, not_met)):
            with (self.subTest(output=output, problems=problems, strict=strict),
                  patch.object(run_tests, "browser_problems", return_value=problems)):
                summary, _ = self.scripted((output, code), expected_status=status,
                                           options=("--require-browser",) if strict else ())
                self.assertIn("skipped for lack of a browser: %d\n" % skips, summary)
                for text in (met, not_met):
                    self.assertEqual(text in summary, text == verdict)
                self.assertEqual(missing[0] in summary, bool(problems))
                self.assertEqual("failures (1):" in summary, output == failing)

    def test_missing_and_broken_browser_tools_are_named(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "qorqut-code/dashboard/tests").mkdir(parents=True)
            module = root / "playwright.js"
            write(module, "exports.chromium = { executablePath: () => %s }\n" % json.dumps(sys.executable))
            broken = root / "broken.js"
            write(broken, "exports.chromium = { executablePath: () => 'no-such-browser' }\n")
            present, absent = (sys.executable,), (str(root / "no-chrome"),)
            for playwright, chrome, expected in (
                    (module, present, []),
                    (root / "absent.js", present, ["Playwright with Chromium is missing or broken: Error: Cannot find"]),
                    (broken, present, ["Playwright with Chromium is missing or broken: Error: no browser at"]),
                    (module, absent, ["command-line Chrome is missing or broken: none of"])):
                environment = {name: value for name, value in os.environ.items() if name != "CHROME_PATH"}
                environment["PLAYWRIGHT_MODULE"] = str(playwright)
                with (self.subTest(playwright=playwright.name, chrome=chrome), patch.object(run_tests, "REPO_ROOT", root),
                      patch.object(run_tests, "CHROME_COMMANDS", chrome), patch.dict(os.environ, environment, clear=True)):
                    problems = run_tests.browser_problems()
                    self.assertEqual(len(problems), len(expected), problems)
                    for problem, start in zip(problems, expected):
                        self.assertIn(start, problem)

    def test_invalid_utf8_invalidates_even_complete_tap_at_exit_zero(self):
        damaged = self.passing.encode().replace(b"control", b"bad\xff")
        summary, progress = self.scripted(((damaged,), 0))
        self.assertIn("suite dashboard: 0 files, 0 tests\n  passed 0, failed 0, errors 1", summary)
        self.assertIn("incomplete TAP (invalid UTF-8), node --test exited with status 0", summary)
        self.assertIn("0/1 file, 0 tests, 0 failed, 1 errors", progress)

    def test_truncated_utf8_preserves_neighbours_and_safe_diagnostics(self):
        cut = "TAP version 13\nnot ok 1 - interrupted\n  error: café 世界".encode()[:-1]
        summary, progress = self.scripted((self.passing, 0), ((cut,), 17), (self.passing, 0))
        self.assertIn("suite dashboard: 2 files, 2 tests\n  passed 2, failed 0, errors 1", summary)
        self.assertIn("incomplete TAP (invalid UTF-8), node --test exited with status 17", summary)
        self.assertIn(r"not ok 1 - interrupted — café 世\xe7\x95", summary)
        self.assertIn("2/3 files, 2 tests, 0 failed, 1 errors", progress)

    def test_valid_utf8_split_across_writes(self):
        tap = self.passing.replace("control", "café 世界").encode()
        split = tap.index("界".encode()) + 1
        summary, _ = self.scripted(((tap[:split], tap[split:]), 0), expected_status=0)
        self.assertIn("passed 1, failed 0, errors 0", summary)

    def test_incomplete_tap_cannot_pass_even_at_exit_zero(self):
        tap = self.passing
        broken = [
            "", tap.split("# todo")[0], tap.replace("# pass 1", "# pass 2"),
            tap.replace("# skipped 0", "# skipped -1").replace("# pass 1", "# pass 2"),
            tap.replace("# todo 0", "# todo invalid"), tap.replace("# pass 1", "# pass 1\n# pass 1"),
            tap.replace("ok 1", "not ok 1"), tap.replace("1..1", "1..2"),
            tap.replace("1..1\n", ""), tap.replace("1..1", "1..1\n1..1"),
            tap.replace("1..1", "Bail out! interrupted\n1..1"), tap + "Bail out!\n",
            tap.replace("ok 1", "ok 2"),
            tap.replace("# pass 1", "# pass 0").replace("# fail 0", "# fail 1"),
            tap.replace("ok 1 - control", "not ok 1 - control\n  ---\n  failureType: 'cancelledByParent'\n  ...")
               .replace("pass 1", "pass 0").replace("fail 0", "fail 1"),
            tap + "ok 2 - extra\n", tap + tap,
            tap.replace("ok 1 - control\n1..1", "1..0").replace("tests 1", "tests 0").replace("pass 1", "pass 0"),
        ]
        for count in ("tests 1", "pass 1", "fail 0", "cancelled 0", "skipped 0", "todo 0"):
            broken.append(tap.replace(f"# {count}\n", ""))
        for stream in broken:
            with self.subTest(stream=stream):
                summary, progress = self.scripted((stream, 0))
                self.assertIn("suite dashboard: 0 files, 0 tests\n  passed 0, failed 0, errors 1", summary)
                self.assertIn("incomplete", summary.lower())
                self.assertNotIn("1/1 file", progress)
                self.assertIn("0/1 file, 0 tests, 0 failed, 1 errors", progress)

    def test_empty_selection_does_not_start_a_child(self):
        err = io.StringIO()
        with patch.object(run_tests, "suite_files", return_value=[]), redirect_stderr(err), \
                patch.object(subprocess, "Popen") as start:
            status = run_tests.main(["--local", "--python", sys.executable, "--suite", "dashboard"])
        start.assert_not_called()
        self.assertEqual(status, 1)
        self.assertIn("suite dashboard has no test file", err.getvalue())

    def test_abort_keeps_unconfirmed_failure_and_complete_neighbours(self):
        partial = "TAP version 13\nok 1 - unconfirmed\nnot ok 2 - broken child\n  error: original detail\n"
        summary, progress = self.scripted((self.passing, 0), (partial, 17), (self.passing, 0))
        self.assertIn("suite dashboard: 2 files, 2 tests\n  passed 2, failed 0, errors 1", summary)
        for text in ("incomplete", "unconfirmed", "not ok 2 - broken child", "original detail",
                     "case1.test.js", "17"):
            self.assertIn(text, summary)
        self.assertIn("2/3 files, 2 tests, 0 failed, 1 errors", progress)
        self.assertNotIn("3/3 files", progress)

    def test_nonzero_exit_after_complete_pass_is_a_run_error(self):
        summary, progress = self.scripted((self.passing, 7))
        self.assertIn("suite dashboard: 1 files, 1 tests\n  passed 1, failed 0, errors 1", summary)
        self.assertIn("status 7", summary)
        self.assertIn("1/1 file, 1 tests, 0 failed, 1 errors", progress)

    def test_suite_hook_reports_the_child_status_once(self):
        tap = self.passing.replace("ok 1 - control", """    ok 1 - nested
    1..1
not ok 1 - suite
  ---
  type: 'suite'
  failureType: 'hookFailed'
  error: 'hook detail'
  ...""").replace("# suites 0", "# suites 1")
        for code in (0, 7):
            with self.subTest(code=code):
                summary, _ = self.scripted((tap, code))
                self.assertIn("suite dashboard: 1 files, 1 tests\n  passed 1, failed 0, errors 1", summary)
                self.assertIn("suite — hook detail", summary)
                self.assertEqual(summary.count(f"status {code}"), 1)

    def test_orphan_suite_failure_keeps_its_detail_but_earns_no_credit(self):
        tap = self.passing.replace("ok 1 - control", """    ok 1 - leaf
    1..1
not ok 1 - parent
  ---
  type: 'suite'
  failureType: 'subtestsFailed'
  error: '1 subtest failed'
  ...""").replace("# suites 0", "# suites 1")
        for code in (0, 15):
            with self.subTest(code=code):
                summary, progress = self.scripted((self.passing, 0), (tap, code))
                self.assertIn("suite dashboard: 1 files, 1 tests\n  passed 1, failed 0, errors 1", summary)
                self.assertIn("unconfirmed failures", summary)
                self.assertIn("not ok 1 - parent — 1 subtest failed", summary)
                self.assertIn(f"status {code}", summary)
                self.assertIn("1/2 files, 1 tests, 0 failed, 1 errors", progress)

    def test_failed_peer_cannot_explain_a_different_suites_failure(self):
        tap = """TAP version 13
    not ok 1 - failed peer
      ---
      error: 'peer error'
      ...
    1..1
not ok 1 - left
  ---
  type: 'suite'
  failureType: 'subtestsFailed'
  ...
    ok 1 - leaf
    1..1
not ok 2 - right
  ---
  type: 'suite'
  failureType: 'subtestsFailed'
  error: '1 subtest failed'
  ...
1..2
# tests 2
# suites 2
# pass 1
# fail 1
# cancelled 0
# skipped 0
# todo 0
"""
        summary, _ = self.scripted((tap, 0))
        self.assertIn("suite dashboard: 0 files, 0 tests\n  passed 0, failed 0, errors 1", summary)
        self.assertIn("unconfirmed failures", summary)
        self.assertIn("not ok 2 - right — 1 subtest failed", summary)
        self.assertIn("not ok 1 - failed peer — peer error", summary)
        self.assertIn("status 0", summary)

    def test_cancellation_is_unsuccessful_even_at_exit_zero(self):
        tap = self.passing.replace("ok 1", "not ok 1").replace("pass 1", "pass 0").replace(
            "cancelled 0", "cancelled 1")
        summary, progress = self.scripted((tap, 0))
        self.assertIn("suite dashboard: 1 files, 1 tests\n  passed 0, failed 0, errors 1", summary)
        self.assertIn("cancelled", summary)
        self.assertIn("control", summary)
        self.assertIn("1/1 file, 1 tests, 0 failed, 1 errors", progress)

    def test_cancelled_child_explains_its_suite_failure(self):
        tap = self.passing.replace("ok 1 - control", """    not ok 1 - child
      ---
      failureType: 'testTimeoutFailure'
      error: 'timed out'
      ...
    1..1
not ok 1 - parent
  ---
  type: 'suite'
  failureType: 'subtestsFailed'
  ...""").replace("# suites 0", "# suites 1").replace("# pass 1", "# pass 0").replace(
            "cancelled 0", "cancelled 1")
        summary, _ = self.scripted((tap, 1))
        self.assertIn("suite dashboard: 1 files, 1 tests\n  passed 0, failed 0, errors 1", summary)
        self.assertIn("child — cancelled: timed out", summary)
        self.assertNotIn("parent —", summary)

    def test_multiline_failure_text_is_not_a_nested_result(self):
        tap = self.passing.replace("ok 1 - control", """not ok 1 - control
  ---
  error: |-
    actual error
    Bail out! detail
    1..2
    not ok 2 - example text
  ...""").replace("pass 1", "pass 0").replace("fail 0", "fail 1")
        summary, _ = self.scripted((tap, 0))
        self.assertIn("suite dashboard: 1 files, 1 tests\n  passed 0, failed 1, errors 0", summary)
        self.assertIn("control — actual error", summary)
        self.assertNotIn("example text", summary)


@unittest.skipUnless(shutil.which("node"), "Node is required for real TAP output")
class NodeCLI(unittest.TestCase):
    def check_run(self, js, status, counts):
        with runner_cli("dashboard", {"sample.test.js": js}, ("--serial", "--jobs", "1")) as (run, directory):
            self.assertEqual(run.returncode, status, run.stdout + run.stderr)
            tests, passed, failed, errors, skipped, todo = counts
            self.assertIn(f"suite dashboard: 1 files, {tests} tests\n  passed {passed}, failed {failed}, "
                          f"errors {errors}, skipped {skipped}, expected failures {todo}, unexpected successes 0",
                          run.stdout)
            self.assertIn(f"1/1 file, {tests} tests, {failed} failed, {errors} errors", run.stderr)
            self.assertEqual((directory / "summary.txt").read_text(encoding="utf-8"), run.stdout)
            return run.stdout

    def test_console_text_before_the_plan_does_not_change_results(self):
        self.check_run("""
const test = require('node:test')
test('first', () => console.log('pass through marker'))
test('second', () => {
  for (const line of ['tests 42', 'pass 1', 'skipped 12', 'Bail out! printed text', '1..17'])
    console.log(line)
})
""", 0, (2, 2, 0, 0, 0, 0))
        summary = self.check_run("""
require('node:test')('actual failure', () => {
  console.log('fail 0')
  throw Error('original error')
})
""", 1, (1, 0, 1, 0, 0, 0))
        self.assertIn("actual failure — original error", summary)

    def test_nested_hook_failure_explains_the_outer_suite_failure(self):
        summary = self.check_run("""
const { describe, it, after } = require('node:test')
describe('outer', () => describe('inner', () => {
  it('good', () => {})
  after(() => { throw Error('own-hook') })
}))
""", 1, (1, 1, 0, 1, 0, 0))
        self.assertEqual(summary.count("inner — own-hook"), 1)
        self.assertNotIn("outer —", summary)

    def test_skip_and_todo_are_distinct_from_success_and_failure(self):
        summary = self.check_run("""
const test = require('node:test')
test.skip('skipped', () => {})
test.todo('pending', () => { throw Error('expected') })
test('planned', t => t.todo('later'))
test('passed', () => {})
""", 0, (4, 1, 0, 0, 1, 2))
        self.assertIn("no failures", summary)

    def test_real_failure_cancel_skip_and_todo(self):
        summary = self.check_run("""
const test = require('node:test')
test.todo('pending', () => { throw Error('expected') })
test('real # TODO in title', () => { throw Error('original message') })
test('cancel me', { timeout: 200 }, () => new Promise(() => {}))
test.skip('skipped', () => {})
""", 1, (4, 0, 1, 1, 1, 1))
        for text in ("real", "TODO in title", "original message", "cancel me", "cancelled"):
            self.assertIn(text, summary)

    def test_nested_test_and_suite_failures_follow_node_totals(self):
        summary = self.check_run("""
const { test, describe, it } = require('node:test')
test('parent', async t => { await t.test('child', () => { throw Error('child detail') }) })
describe('suite', () => {
  it('first', () => { throw Error('first detail') })
  it('second', () => { throw Error('second detail') })
})
""", 1, (4, 0, 4, 0, 0, 0))
        for text in ("parent", "child detail", "first detail", "second detail"):
            self.assertIn(text, summary)

    def test_suite_hook_error_does_not_erase_a_nested_pass(self):
        summary = self.check_run("""
const { describe, it, after } = require('node:test')
describe('suite with cleanup', () => {
  after(() => { throw Error('late hook') })
  it('nested', () => {})
})
""", 1, (1, 1, 0, 1, 0, 0))
        for text in ("suite with cleanup", "late hook"):
            self.assertIn(text, summary)
        self.assertRegex(summary, r"node --test status \d+")


class DashboardTimeLimit(unittest.TestCase):
    def test_a_file_that_never_ends_fails_by_name_and_the_next_file_still_runs(self):
        root = Path(tempfile.mkdtemp(prefix="run-tests-limit "))
        self.addCleanup(shutil.rmtree, root, True)
        folder = root / run_tests.SUITES["dashboard"][0]
        write(folder / "a-stuck.test.js", """
const test = require('node:test')
test('before', () => {})
test('never ends', () => new Promise(() => { setInterval(() => {}, 1000) }))
""")
        write(folder / "b-next.test.js", "require('node:test')('next file', () => {})\n")
        out = io.StringIO()
        with (patch.object(run_tests, "REPO_ROOT", root), patch.object(run_tests, "RUNS_DIR", root / "runs"),
              patch.object(run_tests, "DASHBOARD_FILE_SECONDS", 2), redirect_stdout(out), redirect_stderr(io.StringIO())):
            status = run_tests.main(["--local", "--python", sys.executable, "--no-cache",
                                     "--suite", "dashboard", "--jobs", "1"])
        summary = out.getvalue()
        self.assertEqual(status, 1, summary)
        self.assertIn("suite dashboard: 2 files, 3 tests\n  passed 2, failed 0, errors 1,", summary)
        # Node versions differ in what they time out: the file, or the test in it.
        self.assertRegex(summary, r"(a-stuck\.test\.js|never ends) — cancelled: test timed out after 2000ms")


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
        self.assertEqual(run_tests.SUITES["email"], ("services/email-engine/tests", "python"))
        self.assertEqual(run_tests.SUITES["telegram"], ("qorqut-code/extensions/telegram/tests", "python"))
        self.assertEqual(run_tests.SUITES["dashboard"], ("qorqut-code/dashboard/tests", "node"))

    def test_email_list_and_filter_work_alone_and_in_all(self):
        with tempfile.TemporaryDirectory() as folder:
            root = fake_repository(Path(folder))
            for directory, _ in run_tests.SUITES.values():
                (root / directory).mkdir(parents=True, exist_ok=True)
            with patch.object(run_tests, "REPO_ROOT", root):
                for suite in ("email", "all"):
                    for mode in ([], ["--installed"]):
                        output = io.StringIO()
                        args = ["--local", "--jobs", "1", "--suite", suite, "--list", "-k", "test_portable*"]
                        with self.subTest(suite=suite, mode=mode), redirect_stdout(output):
                            self.assertEqual(run_tests.main(args + mode), 0)
                            self.assertIn("selected 1 file ", output.getvalue())
                            self.assertIn("services/email-engine/tests/test_portable_start.py", output.getvalue())

    def test_telegram_list_and_filter_work_alone_and_in_all(self):
        with tempfile.TemporaryDirectory() as folder:
            root = fake_repository(Path(folder))
            for directory, _ in run_tests.SUITES.values():
                (root / directory).mkdir(parents=True, exist_ok=True)
            with patch.object(run_tests, "REPO_ROOT", root):
                for suite in ("telegram", "all"):
                    for mode in ([], ["--installed"]):
                        output = io.StringIO()
                        args = ["--local", "--jobs", "1", "--suite", suite, "--list",
                                "-k", "test_owner_input_managed*"]
                        with self.subTest(suite=suite, mode=mode), redirect_stdout(output):
                            self.assertEqual(run_tests.main(args + mode), 0)
                            self.assertIn("selected 1 file ", output.getvalue())
                            self.assertIn("qorqut-code/extensions/telegram/tests/test_owner_input_managed.py",
                                          output.getvalue())

    def test_a_name_shared_by_two_suites_lists_and_selects_each_copy(self):
        with tempfile.TemporaryDirectory() as folder:
            root = fake_repository(Path(folder))
            for directory, _ in run_tests.SUITES.values():
                (root / directory).mkdir(parents=True, exist_ok=True)
            app = "qorqut-code/app/tests/test_signoff_acknowledge.py"
            telegram = "qorqut-code/extensions/telegram/tests/test_signoff_acknowledge.py"
            with patch.object(run_tests, "REPO_ROOT", root):
                output = io.StringIO()
                args = ["--local", "--jobs", "1", "--suite", "all", "--list", "-k", "test_signoff_acknowledge*"]
                with redirect_stdout(output):
                    self.assertEqual(run_tests.main(args), 0)
                self.assertIn("selected 2 files ", output.getvalue())
                self.assertIn(app, output.getvalue())
                self.assertIn(telegram, output.getvalue())
                # An edit to one copy selects only that copy; the other suite's file is not chosen by name.
                for path in (app, telegram):
                    with self.subTest(path=path):
                        selection = run_tests.select_for_changed([path], root, ["app", "telegram"], use_cache=False)
                        self.assertEqual(list(selection), [path])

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
