"""The test environment tool: the source path of a checkout and the idempotent virtualenv."""
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest import mock

TOOL = Path(__file__).resolve().parents[1] / "test_env.py"
REPOSITORY = Path(__file__).resolve().parents[3]

spec = importlib.util.spec_from_file_location("test_env", TOOL)
test_env = importlib.util.module_from_spec(spec)
spec.loader.exec_module(test_env)

# A checkout that holds every first-party layer, the email engine and two extension folders (never listed).
FULL = (("qorqut-system/src/qorqut_system", "dir"), ("qorqut-agentic/src/qorqut_agentic", "dir"),
        ("qorqut-code/qorqut-operations/qorqut_operations", "dir"), ("qorqut-code/qorqut-context/qorqut_context", "dir"),
        ("qorqut-code/app/qorqut", "dir"), ("dependencies/document-history/src/qorqut_docs_versioning", "dir"),
        ("services/email-engine/engine_email", "dir"),
        ("qorqut-code/extensions/fastmail/code/qorqut_fastmail", "dir"),
        ("qorqut-code/extensions/telegram/code/qorqut_telegram", "dir"))


class CheckoutCase(unittest.TestCase):
    def checkout(self, tree):
        """A throwaway checkout folder with the given parts (``"file"`` parts become empty files)."""
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        for part, kind in tree:
            place = root / part
            if kind == "dir":
                place.mkdir(parents=True)
            else:
                place.parent.mkdir(parents=True, exist_ok=True)
                place.write_text("")
        return root

    def constraints(self, root, text="# constraints\n"):
        """The constraints file a ``create`` test reads, written into the checkout at ``root``."""
        place = root / "qorqut-code" / "app" / "service-constraints.txt"
        place.parent.mkdir(parents=True, exist_ok=True)
        place.write_text(text)
        return place

    def ready_venv(self):
        """A throwaway virtualenv whose interpreter file exists, so ``create`` never builds one."""
        holder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, holder, ignore_errors=True)
        venv = holder / "venv"
        test_env.venv_python(venv).parent.mkdir(parents=True)
        test_env.venv_python(venv).write_text("")
        return venv


class SourcePaths(CheckoutCase):
    def test_every_layer_is_listed_in_import_order(self):
        root = self.checkout(FULL)
        self.assertEqual([Path(place).relative_to(root).as_posix() for place in test_env.source_paths(root)],
                         ["qorqut-system/src", "qorqut-agentic/src", "qorqut-code/qorqut-operations",
                          "qorqut-code/qorqut-context", "qorqut-code/app", "dependencies/document-history/src",
                          "services/email-engine"])

    def test_a_layer_the_checkout_does_not_hold_is_left_out(self):
        root = self.checkout(tuple(part for part in FULL if part[0] != "qorqut-agentic/src/qorqut_agentic"))
        places = test_env.source_paths(root)
        self.assertEqual(len(places), 6)
        self.assertFalse(any("qorqut-agentic" in place for place in places))

    def test_the_email_engine_is_a_source_only_while_it_is_a_package(self):
        root = self.checkout(tuple(part for part in FULL if part[0] != "services/email-engine/engine_email"))
        self.assertFalse(any("email-engine" in place for place in test_env.source_paths(root)))
        (root / "services" / "email-engine" / "engine_email").mkdir(parents=True)
        self.assertIn(str(root / "services" / "email-engine"), test_env.source_paths(root))

    def test_extension_code_folders_are_not_listed(self):
        # CI's installed environment holds no extension package either: a test that loads an extension puts its own
        # copy of the code folder on the path, and the loader refuses a module that does not come from that copy.
        root = self.checkout((*FULL, ("qorqut-code/extensions/mail/code/qorqut_mail", "dir")))
        self.assertFalse(any("extensions" in place for place in test_env.source_paths(root)))

    def test_this_checkouts_paths_name_every_layer_and_no_extension(self):
        places = [Path(place).relative_to(REPOSITORY).as_posix() for place in test_env.source_paths(REPOSITORY)]
        self.assertEqual(places[:6], ["qorqut-system/src", "qorqut-agentic/src", "qorqut-code/qorqut-operations",
                                      "qorqut-code/qorqut-context", "qorqut-code/app",
                                      "dependencies/document-history/src"])
        self.assertFalse(any(place.startswith("qorqut-code/extensions/") for place in places))

    def test_the_repository_is_found_above_the_current_directory(self):
        self.assertEqual(test_env.find_repository(Path(__file__).resolve().parent), REPOSITORY)
        outside = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, outside, ignore_errors=True)
        with self.assertRaises(ValueError):
            test_env.find_repository(outside)


class Commands(unittest.TestCase):
    def test_paths_prints_the_current_repository_one_path_per_line(self):
        done = subprocess.run([sys.executable, str(TOOL), "paths"], cwd=REPOSITORY / "qorqut-code" / "app",
                              capture_output=True, text=True, check=True)
        self.assertEqual(done.stdout.splitlines(), test_env.source_paths(REPOSITORY))

    def test_paths_names_the_repository_of_the_current_directory(self):
        done = subprocess.run([sys.executable, str(TOOL), "paths"], cwd=REPOSITORY / "qorqut-agentic",
                              capture_output=True, text=True, check=True)
        first = Path(done.stdout.splitlines()[0])
        self.assertEqual(first, REPOSITORY / "qorqut-system" / "src")

    @unittest.skipIf(os.name != "posix", "the virtualenv layout differs there")
    def test_path_prints_the_shared_venvs_interpreter_only_once_it_exists(self):
        home = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, home, ignore_errors=True)
        with mock.patch.dict(os.environ, {"HOME": str(home)}):
            errors = io.StringIO()
            with contextlib.redirect_stderr(errors):
                self.assertEqual(test_env.main(["path"]), 1)
            self.assertIn("run 'python3 qorqut-code/tools/test_env.py create' first", errors.getvalue())
            python = home / ".cache" / "qorqut-tests" / "venv" / "bin" / "python"
            python.parent.mkdir(parents=True)
            python.write_text("")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(test_env.main(["path"]), 0)
            self.assertEqual(out.getvalue().strip(), str(python))


class Create(CheckoutCase):
    def test_an_unchanged_constraints_digest_installs_nothing(self):
        root = self.checkout(FULL)
        constraints = self.constraints(root)
        venv = self.ready_venv()
        (venv / test_env.STATE_NAME).write_text(json.dumps({"constraints_sha256":
                                                            test_env.constraints_digest(constraints)}))
        out = io.StringIO()
        with mock.patch.object(test_env.subprocess, "run") as run, contextlib.redirect_stdout(out):
            self.assertFalse(test_env.create(root, venv=venv))
        run.assert_not_called()
        self.assertIn("up to date", out.getvalue())

    def test_a_changed_digest_installs_the_ci_way(self):
        root = self.checkout(FULL)
        constraints = self.constraints(root)
        venv = self.ready_venv()
        (venv / test_env.STATE_NAME).write_text(json.dumps({"constraints_sha256": "0" * 64}))
        calls = []

        def run(command, *rest, **keywords):
            calls.append(command)
            return NS(returncode=0)

        out = io.StringIO()
        with mock.patch.object(test_env.subprocess, "run", run), contextlib.redirect_stdout(out):
            self.assertTrue(test_env.create(root, venv=venv))
        self.assertIn("holds the third-party packages", out.getvalue())
        self.assertEqual(calls[0], [str(test_env.venv_python(venv)), "-m", "pip", "install",
                                    "setuptools>=77.0.3", "wheel", "psutil>=7,<8"])
        self.assertEqual(calls[1][:7], [str(test_env.venv_python(venv)), "-m", "pip", "install",
                                        "--no-build-isolation", "-c", str(constraints)])
        self.assertEqual(calls[1][7:], [str(root / name) for name in (*test_env.LOCAL_PACKAGES,
                                                                       "qorqut-code/app[service]")])
        self.assertEqual(json.loads((venv / test_env.STATE_NAME).read_text()),
                         {"constraints_sha256": test_env.constraints_digest(constraints)})

    def test_a_failed_install_leaves_no_state_behind(self):
        root = self.checkout(FULL)
        self.constraints(root)
        venv = self.ready_venv()

        def run(command, *rest, **keywords):
            return NS(returncode=1)

        with mock.patch.object(test_env.subprocess, "run", run), self.assertRaises(SystemExit):
            test_env.create(root, venv=venv)
        self.assertFalse((venv / test_env.STATE_NAME).exists())

    def test_create_needs_the_constraints_file(self):
        root = self.checkout(FULL)
        venv = self.ready_venv()
        with self.assertRaises(SystemExit):
            test_env.create(root, venv=venv)


if __name__ == "__main__":
    unittest.main()
