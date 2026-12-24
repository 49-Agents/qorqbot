import importlib.util
from pathlib import Path
import re
import subprocess
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("changes", Path(__file__).resolve().parents[1] / "changes.py")
changes = importlib.util.module_from_spec(spec)
spec.loader.exec_module(changes)

REPOSITORY = Path(__file__).resolve().parents[4]


def shared_files(root):
    """The files outside the dashboard that its tests name, and the names among them that lead to no file."""
    tests = root / "qorqut-code/dashboard/tests"
    loaded, missing = set(), set()
    for test in tests.glob("*.js"):
        for name in re.findall(r"""['"`]((?:\.\./|qorqut-)[^'"`\s]+\.\w+)['"`]""", test.read_text(encoding="utf-8")):
            # A test names a file from its own folder, the dashboard or the repository.
            files = {path for base in (tests, tests.parent, root) if (path := (base / name).resolve()).is_file()}
            outside = {path for path in files if root in path.parents and tests.parent not in path.parents}
            loaded.update(path.relative_to(root).as_posix() for path in outside)
            if not files and re.match(r"(\.\./)*(app|extensions|tools|services|qorqut-[\w-]+)/", name):
                missing.add(f"{test.name}: {name}")
    return loaded, missing


class ChangeSelection(unittest.TestCase):
    def enabled(self, *paths):
        return {key for key, value in changes.select(paths).items() if value}

    def test_dashboard_and_application_edits_do_not_build_installers(self):
        self.assertEqual(self.enabled("qorqut-code/dashboard/app.css"), {"dashboard"})
        self.assertEqual(self.enabled("qorqut-code/app/qorqut/agents/attention.py"), {"backend"})
        self.assertEqual(self.enabled("qorqut-code/app/qorqut/service/web.py"), {"backend", "dashboard"})
        self.assertEqual(self.enabled("qorqut-code/tools/run_tests.py"), {"backend", "dashboard"})
        self.assertEqual(self.enabled("qorqut-code/app/qorqut/browser/cookie_banners.js"), {"backend", "dashboard"})

    def test_the_system_layer_runs_the_backend_and_builds_the_installer(self):
        for path in ("qorqut-system/src/qorqut_system/locks.py",
                     "qorqut-system/tests/test_private_files.py",
                     "qorqut-system/pyproject.toml"):
            with self.subTest(path=path):
                self.assertEqual(self.enabled(path), {"backend", "distribution"})

    def test_bundled_extensions_run_the_backend_and_build_the_installer(self):
        for path in ("qorqut-code/extensions/google/code/qorqut_google/calendar.py",
                     "qorqut-code/extensions/treg/code/qorqut_treg/operations.py",
                     "qorqut-code/extensions/openrouter/code/qorqut_openrouter/extension.py",
                     "qorqut-code/extensions/google/code/qorqut_google/extension.py",
                     "qorqut-code/extensions/slack/code/qorqut_slack/extension.py",
                     "qorqut-code/extensions/fastmail/code/qorqut_fastmail/extension.py"):
            with self.subTest(path=path):
                self.assertEqual(self.enabled(path), {"backend", "distribution"})

    def test_built_in_google_changes_qualify_the_download_not_optional_bundles(self):
        path = "qorqut-code/extensions/google/code/qorqut_google/extension.py"
        self.assertEqual(self.enabled(path), {"backend", "distribution"})
        self.assertEqual(changes.connector_selection([path]), "none")

    def test_docs_skip_but_managed_instructions_and_prompts_run(self):
        self.assertEqual(self.enabled("RELEASES.md", "qorqut-code/docs/INSTALLATION.md"), set())
        for path in ("qorqut-agentic/src/qorqut_agentic/resources/defaults/roles/owner.md",
                     "qorqut-code/app/qorqut/agentic/assets/reply.md",
                     "qorqut-code/qorqut-context/qorqut_context/prompts/fill.md"):
            with self.subTest(path=path):
                self.assertIn("backend", self.enabled(path))

    def test_shared_installation_contracts_qualify_connectors(self):
        for path in ("qorqut-code/app/qorqut/extensions.py",
                     "qorqut-code/app/qorqut/bootstrap/extension_install.py",
                     "qorqut-code/app/qorqut/composition/assembly.py",
                     "qorqut-code/app/service-constraints.txt",
                     "qorqut-code/qorqut-operations/pyproject.toml",
                     "qorqut-code/tools/prepare-local.py"):
            with self.subTest(path=path):
                self.assertTrue({"backend", "distribution", "connectors"} <= self.enabled(path))

    def test_built_in_whatsapp_changes_qualify_the_download_not_optional_bundles(self):
        for path in ("qorqut-code/extensions/whatsapp/native/main.go", "qorqut-code/extensions/whatsapp/extension.yaml",
                     "qorqut-code/extensions/whatsapp/code/qorqut_whatsapp/extension.py",
                     "qorqut-code/extensions/whatsapp/plugin/skills/whatsapp/SKILL.md",
                     "qorqut-code/extensions/whatsapp/tools/build.py"):
            with self.subTest(path=path):
                self.assertEqual(self.enabled(path), {"backend", "distribution"})
                self.assertEqual(changes.connector_selection([path]), "none")

    def test_built_in_slack_changes_qualify_the_download_not_optional_bundles(self):
        path = "qorqut-code/extensions/slack/code/qorqut_slack/extension.py"
        self.assertEqual(self.enabled(path), {"backend", "distribution"})
        self.assertEqual(changes.connector_selection([path]), "none")

    def test_built_in_fastmail_changes_qualify_the_download_not_optional_bundles(self):
        for path in ("qorqut-code/extensions/fastmail/code/qorqut_fastmail/extension.py", "qorqut-code/extensions/fastmail/extension.yaml",
                     "qorqut-code/extensions/fastmail/plugin/skills/fastmail/SKILL.md"):
            with self.subTest(path=path):
                self.assertEqual(self.enabled(path), {"backend", "distribution"})
                self.assertEqual(changes.connector_selection([path]), "none")

    def test_unknown_paths_and_ci_changes_fail_closed(self):
        for path in ("new-build-input", ".github/workflows/checks.yml"):
            self.assertEqual(self.enabled(path), set(changes.CHECKS))
        self.assertTrue(all(changes.select([], full=True).values()))

    def test_connector_changes_do_not_rebuild_unrelated_go_helper(self):
        self.assertEqual(changes.connector_selection(["services/email-engine/engine_email/http.py"]), "none")
        self.assertEqual(changes.connector_selection(["qorqut-code/dashboard/app.css"]), "none")
        self.assertEqual(changes.connector_selection(["qorqut-code/app/qorqut/extensions.py"]), "all")
        self.assertEqual(changes.connector_selection([], full=True), "all")
        self.assertEqual(changes.connector_selection(["services/email-engine/engine_email/http.py",
            "qorqut-code/extensions/whatsapp/native/main.go"]), "none")
        # The folder that held the optional package is gone: a path under it is an unclassified build input again.
        self.assertEqual(changes.connector_selection(["extensions/qorqut-fastmail/provider.py"]), "all")

    def test_built_in_telegram_changes_qualify_the_download_not_optional_bundles(self):
        for path in ("qorqut-code/extensions/telegram/extension.yaml",
                     "qorqut-code/extensions/telegram/code/qorqut_telegram/extension.py",
                     "qorqut-code/extensions/telegram/code/qorqut_telegram/tables.py",
                     "qorqut-code/extensions/telegram/plugin/instructions/setup.md"):
            with self.subTest(path=path):
                self.assertEqual(self.enabled(path), {"backend", "distribution"})
                self.assertEqual(changes.connector_selection([path]), "none")

    def test_each_kind_of_suite_input_selects_its_checks(self):
        installer = {"backend", "distribution"}
        for path, checks in (
                ("services/email-engine/engine_email/http.py", installer | {"connectors"}),
                ("services/email-engine/tests/test_accounts_support.py", installer | {"connectors"}),
                ("qorqut-code/extensions/telegram/tests/telegram_store.py", installer),
                ("qorqut-code/extensions/telegram/plugin/instructions/setup.md", installer),
                ("qorqut-code/extensions/whatsapp/extension.yaml", installer),
                ("qorqut-code/qorqut-context/qorqut_context/prompts/propagator.md", {"backend"}),
                ("qorqut-agentic/src/qorqut_agentic/resources/defaults/user-preferences/SKILL.md", {"backend"}),
                ("qorqut-code/app/qorqut/outbound_files/sources.py", {"backend"})):
            with self.subTest(path=path):
                self.assertTrue((REPOSITORY / path).is_file())
                self.assertEqual(self.enabled(path), checks)

    def test_files_the_dashboard_tests_load_run_the_dashboard(self):
        loaded, missing = shared_files(REPOSITORY)
        self.assertEqual(missing, set())
        self.assertIn("qorqut-code/extensions/whatsapp/code/qorqut_whatsapp/assets/whatsapp.js", loaded)
        self.assertIn("qorqut-code/app/qorqut/extension_connections.py", loaded)
        for path in sorted(loaded):
            with self.subTest(path=path):
                self.assertLessEqual({"backend", "dashboard"}, self.enabled(path))

    def test_a_shared_file_that_does_not_exist_is_noticed(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            tests = root / "qorqut-code/dashboard/tests"
            tests.mkdir(parents=True)
            (root / "qorqut-code/app").mkdir()
            (root / "qorqut-code/app/real.py").touch()
            (tests / "sample.test.js").write_text(
                "read('../app/real.py'); read('../app/misspelt.py'); read(`../../app/${name}.js`);\n"
                "read('qorqut-code/extensions/gone/assets/gone.js'); read('../js/removed.js'); read('../app.js');\n")
            loaded, missing = shared_files(root)
        self.assertEqual(loaded, {"qorqut-code/app/real.py"})
        self.assertEqual(missing, {"sample.test.js: ../app/misspelt.py", "sample.test.js: ../../app/${name}.js",
                                   "sample.test.js: qorqut-code/extensions/gone/assets/gone.js"})

    def test_moves_keep_both_path_owners(self):
        with tempfile.TemporaryDirectory() as folder:
            def git(*args):
                return subprocess.check_output(["git", "-C", folder, *args], text=True).strip()
            git("init", "-q")
            git("config", "user.name", "CI test")
            git("config", "user.email", "ci@example.invalid")
            root = Path(folder)
            old = root / "qorqut-code/app/qorqut/extensions.py"
            old.parent.mkdir(parents=True)
            old.write_text("contract\n")
            git("add", ".")
            git("commit", "-qm", "before")
            base = git("rev-parse", "HEAD")
            new = root / "qorqut-code/docs/removed.txt"
            new.parent.mkdir(parents=True)
            old.rename(new)
            git("add", "-A")
            git("commit", "-qm", "after")
            run = subprocess.run
            with patch.object(changes.subprocess, "run", side_effect=lambda args, **kw: run(args, cwd=folder, **kw)):
                paths = changes.changed_paths({"pull_request": {"base": {"sha": base}}}, "pull_request", "HEAD")
            self.assertIn("connectors", self.enabled(*paths))


if __name__ == "__main__":
    unittest.main()
