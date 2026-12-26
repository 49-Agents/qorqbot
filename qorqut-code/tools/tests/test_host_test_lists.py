"""Guard the hand-kept host test lists in ``run_tests.py`` against the real checkout.

``EMAIL_HOST_TESTS`` and ``TELEGRAM_HOST_TESTS`` are names, not imports: the runner keeps those
app tests even when no import edge reaches them. A stale list is silent -- a renamed host test or a
new host test missing from the list is simply not run after an engine or extension edit. These
tests fail loudly instead, and they run against the checkout they live in:

* every ``EMAIL_HOST_TESTS`` entry is the prefix of at least one existing app test file (the
  runner matches those entries with ``file_name(name).startswith(entry)``);
* every ``TELEGRAM_HOST_TESTS`` entry is the exact name of an existing app test file;
* every app test that visibly uses the mail engine is selected after a change to an
  ``engine_email`` module;
* every app test that visibly loads ``qorqut_telegram`` is selected after a change to the
  Telegram package.

The selection checks bypass the runner's import cache (``use_cache=False``): the cache lives in
the user's home, so a stale entry from an earlier run could otherwise hide a changed importer
and make this guard depend on earlier runs.

The visible-use signs are deliberately narrow, so the guard does not fire on incidental mentions:

* mail engine: the file names ``engine_email`` anywhere, or it has a line naming both
  ``mail_engine`` and ``supervisor``;
* Telegram: the file contains an import statement of ``qorqut_telegram`` (``import`` or
  ``from ... import ...``) or loads it by name (``importlib.import_module('qorqut_telegram')``).
  A mere string mention of the word "telegram" is not a sign.

Remaining limit: a test that starts the whole service without naming the engine or the extension
has no visible sign to scan for -- ``test_server_first_start.py`` and
``test_managed_retire_contract_retired.py`` are like that. For those, only the existence check
applies: their names stay on the lists, but nothing here can notice a whole-service starter that
was never added to a list. No tracer is built for them.

The ``SyntheticFailure`` tests prove the guard's two halves fail on a disposable fake repository:
a synthetic entry that matches no app test file, and a synthetic app test that visibly uses the
engine (or loads Telegram) but is not selected.
"""
import ast
import importlib.util
from pathlib import Path
import re
import shutil
import tempfile
import unittest
from unittest.mock import patch

TOOLS = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("run_tests", TOOLS / "run_tests.py")
run_tests = importlib.util.module_from_spec(spec)
spec.loader.exec_module(run_tests)

TELEGRAM_PACKAGE = "qorqut_telegram"

_ENGINE_MENTION = re.compile(r"\bengine_email\b")


def a_package_change(repo_root, package):
    """One real module of a package, so the selection sees the same edit the list is meant for."""
    modules = sorted(path for path in (Path(repo_root) / package).glob("*.py"))
    if not modules:
        raise AssertionError("no module under %s; the guard cannot simulate an edit there" % package)
    return modules[0].relative_to(repo_root).as_posix()


def write(path, text=""):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def app_test_files(repo_root):
    return run_tests.suite_files("app", repo_root)


def visible_engine_users(repo_root):
    """App tests that name the engine or the mail engine supervisor, with the matched sign."""
    users = {}
    for name in app_test_files(repo_root):
        text = (Path(repo_root) / name).read_text(encoding="utf-8", errors="replace")
        if _ENGINE_MENTION.search(text):
            users[name] = "names engine_email"
        elif any("mail_engine" in line and "supervisor" in line for line in text.splitlines()):
            users[name] = "names the mail engine supervisor"
    return users


def telegram_loads(tree):
    """The dotted qorqut_telegram names one module parses as importing or loading by name."""
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names if _names_telegram(alias.name))
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0 and node.module and _names_telegram(node.module):
                names.add(node.module)
        elif isinstance(node, ast.Call):
            called = getattr(node.func, "attr", None) or getattr(node.func, "id", None)
            argument = node.args[0] if node.args else None
            if called in ("import_module", "__import__") and isinstance(argument, ast.Constant) \
                    and isinstance(argument.value, str) and _names_telegram(argument.value):
                names.add(argument.value)
    return names


def _names_telegram(dotted):
    return dotted.split(".")[0] == TELEGRAM_PACKAGE


def visible_telegram_users(repo_root):
    """App tests that load the Telegram package, with the dotted names they load."""
    users = {}
    for name in app_test_files(repo_root):
        text = (Path(repo_root) / name).read_text(encoding="utf-8", errors="replace")
        if TELEGRAM_PACKAGE not in text:
            continue
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError):
            continue                    # an unparseable test file is the runner's problem, not this guard's
        names = telegram_loads(tree)
        if names:
            users[name] = "loads %s" % ", ".join(sorted(names))
    return users


def stale_email_entries(repo_root):
    """EMAIL_HOST_TESTS entries that are not the prefix of any app test file."""
    names = [run_tests.file_name(path) for path in app_test_files(repo_root)]
    return [entry for entry in run_tests.EMAIL_HOST_TESTS
            if not any(name.startswith(entry) for name in names)]


def stale_telegram_entries(repo_root):
    """TELEGRAM_HOST_TESTS entries that are not the exact name of an app test file."""
    names = set(run_tests.file_name(path) for path in app_test_files(repo_root))
    return [entry for entry in run_tests.TELEGRAM_HOST_TESTS if entry not in names]


def unselected(repo_root, users, change):
    """The visible users the runner would not select after a change to change.

    The saved import cache is bypassed: it lives in the user's home, so a stale entry from an
    earlier run could hide a changed importer and make this guard depend on earlier runs.
    """
    selected = run_tests.select_for_changed([change], repo_root, ["app"], use_cache=False)
    return sorted(name for name in users if name not in selected)


class HostTestLists(unittest.TestCase):
    """The lists and the visible users, checked against the checkout this file runs in."""

    root = run_tests.REPO_ROOT

    def test_every_email_entry_matches_an_app_test_file(self):
        stale = stale_email_entries(self.root)
        self.assertEqual(stale, [], "EMAIL_HOST_TESTS entries match no app test file: %s"
                         % ", ".join(stale))

    def test_every_telegram_entry_matches_an_app_test_file(self):
        stale = stale_telegram_entries(self.root)
        self.assertEqual(stale, [], "TELEGRAM_HOST_TESTS entries match no app test file: %s"
                         % ", ".join(stale))

    def test_every_app_test_that_names_the_engine_is_selected_for_an_engine_edit(self):
        users = visible_engine_users(self.root)
        self.assertTrue(users, "the visible-use sign matches no app test; the guard can no longer "
                               "see the mail engine")
        missing = unselected(self.root, users, a_package_change(self.root, run_tests.EMAIL_PACKAGE))
        self.assertEqual(missing, [], "app tests name the mail engine but are not selected after "
                                      "an %s edit: %s" % (run_tests.EMAIL_PACKAGE, ", ".join(missing)))

    def test_every_app_test_that_loads_telegram_is_selected_for_a_telegram_edit(self):
        users = visible_telegram_users(self.root)
        self.assertTrue(users, "the visible-use sign matches no app test; the guard can no longer "
                               "see the Telegram extension")
        missing = unselected(self.root, users, a_package_change(self.root, run_tests.TELEGRAM_PACKAGE))
        self.assertEqual(missing, [], "app tests load %s but are not selected after a %s edit: %s"
                         % (TELEGRAM_PACKAGE, run_tests.TELEGRAM_PACKAGE, ", ".join(missing)))


class SyntheticFailure(unittest.TestCase):
    """The guard against a disposable fake checkout: a stale entry and a visible, unselected test."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="host-test-lists "))
        self.addCleanup(shutil.rmtree, self.root, True)
        write(self.root / "qorqut-code/app/tests/test_plain.py", "import unittest\n")

    def test_a_stale_email_entry_is_reported_by_name(self):
        with patch.object(run_tests, "EMAIL_HOST_TESTS", ("test_absent_mail_",)):
            self.assertEqual(stale_email_entries(self.root), ["test_absent_mail_"])

    def test_a_stale_telegram_entry_is_reported_by_name(self):
        with patch.object(run_tests, "TELEGRAM_HOST_TESTS", ("test_absent_telegram.py",)):
            self.assertEqual(stale_telegram_entries(self.root), ["test_absent_telegram.py"])

    def test_an_unlisted_engine_host_is_reported_by_name(self):
        path = "qorqut-code/app/tests/test_engine_sign_extra.py"
        write(self.root / path, '"""Names engine_email but is not on EMAIL_HOST_TESTS."""\n')
        write(self.root / (run_tests.EMAIL_PACKAGE + "/__init__.py"))
        change = a_package_change(self.root, run_tests.EMAIL_PACKAGE)
        write(self.root / change)
        self.assertEqual(unselected(self.root, visible_engine_users(self.root), change), [path])

    def test_an_unlisted_telegram_host_is_reported_by_name(self):
        path = "qorqut-code/app/tests/test_telegram_sign_extra.py"
        write(self.root / path, "import importlib\n\ndef load():\n"
                                "    return importlib.import_module('qorqut_telegram')\n")
        write(self.root / (run_tests.TELEGRAM_PACKAGE + "/__init__.py"))
        change = a_package_change(self.root, run_tests.TELEGRAM_PACKAGE)
        write(self.root / change)
        self.assertEqual(unselected(self.root, visible_telegram_users(self.root), change), [path])


if __name__ == "__main__":
    unittest.main()