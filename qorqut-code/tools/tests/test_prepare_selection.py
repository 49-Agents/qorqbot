"""The extensions prepare-local.py can add, and the receipt checker that expects them."""
import contextlib
import importlib.util
import io
from pathlib import Path
import tempfile
import unittest

TOOLS = Path(__file__).resolve().parents[1]
APP_TOOLS = TOOLS.parent / "app" / "tools"


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class PreparedSelection(unittest.TestCase):
    def test_the_content_creation_wheels_are_not_an_option(self):
        prepare = load("prepare_local_selection", TOOLS / "prepare-local.py")
        with tempfile.TemporaryDirectory() as folder:
            errors = io.StringIO()
            with contextlib.redirect_stderr(errors), self.assertRaises(SystemExit) as stopped:
                prepare.main(["--source-root", folder, "--output", folder + "-prepared", "--with-content"])
        self.assertEqual(stopped.exception.code, 2)
        self.assertIn("unrecognized arguments: --with-content", errors.getvalue())

    def test_the_receipt_checker_expects_no_content_wheels(self):
        checker = load("check_installed_host_selection", APP_TOOLS / "check_installed_host.py")
        self.assertEqual(sorted(checker.SELECTED_WHEELS), ["fastmail", "google", "openrouter", "paper", "slack"])
        for wheels in checker.SELECTED_WHEELS.values():
            self.assertFalse({"content-library", "qorqut-content"} & set(wheels))


if __name__ == "__main__":
    unittest.main()
