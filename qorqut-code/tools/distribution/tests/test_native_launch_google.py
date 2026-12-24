"""Google is a built-in extension folder under the extension contract, so the launcher selects nothing for it. An installation made
before that (its selection names the Google connection or the retired Google Calendar extension) is handed to the app's
carry-over with the installation's own Python (the work itself is tested with the app: ``app/tests/test_google_carry_over.py``),
``./qorqbot calendar-connect`` runs the helper from the folder's code, and a preparation builds no Google wheel.

    python3.12 -m unittest discover -s tools/distribution/tests -v
"""
from contextlib import redirect_stderr
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import native_launch  # noqa: E402
from native_launch import (BUNDLED_FACTORIES, GOOGLE_CALENDAR_FACTORY, GOOGLE_CARRY_FAILED, GOOGLE_FACTORY, calendar_connect_command,  # noqa: E402
                           migrate_google)

TREG = {'factory': native_launch.TREG_FACTORY, 'config': {}}
GOOGLE = {'factory': GOOGLE_FACTORY, 'config': {}}
CALENDAR = {'factory': GOOGLE_CALENDAR_FACTORY, 'config': {}}
PREPARE_LOCAL = Path(__file__).resolve().parents[2] / 'prepare-local.py'


def load_prepare_local():
    spec = importlib.util.spec_from_file_location('prepare_local', PREPARE_LOCAL)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class GoogleLauncherTests(unittest.TestCase):
    """The launcher keeps the cheap part only: it finds out whether there is anything to carry and, if so, runs the app's
    carry-over with the installation's own Python. ``subprocess.run`` is a fake here: nothing is started."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.instance = self.root / 'instance'
        (self.instance / 'config').mkdir(parents=True)
        self.config = self.instance / 'config/extensions.json'
        self.env = {'PATH': '/usr/bin', 'QORQUT_TIMEZONE': 'UTC'}
        self.command = [self.root / 'runtime/venv/bin/python', '-I', '-B', '-m', 'qorqut.bootstrap.google_carry_over',
                        '--instance-root', self.instance]

    def selection(self, *entries):
        self.config.write_text(json.dumps({'extensions': list(entries)}))

    def migrate(self, **options):
        """(the answer, the fake ``subprocess.run``, what went to standard error)."""
        errors = io.StringIO()
        options.setdefault('return_value', mock.Mock(returncode=0))
        with mock.patch.object(native_launch.subprocess, 'run', **options) as fake, redirect_stderr(errors):
            answer = migrate_google(self.root, self.env)
        return answer, fake, errors.getvalue()

    def test_the_factories_are_the_package_names_and_the_updater_still_accepts_the_old_entry(self):
        self.assertEqual(GOOGLE_FACTORY, 'qorqut_google.extension:create')
        self.assertEqual(GOOGLE_CALENDAR_FACTORY, 'qorqut_google_calendar.extension:create')
        self.assertIn(GOOGLE_FACTORY, BUNDLED_FACTORIES)          # an installation that still has the entry must update
        self.assertNotIn(GOOGLE_CALENDAR_FACTORY, BUNDLED_FACTORIES)

    def test_the_launcher_selects_nothing_for_google_any_more(self):
        self.assertFalse(hasattr(native_launch, 'select_google'))

    def test_nothing_to_carry_starts_nothing(self):
        self.selection(TREG)
        answer, fake, said = self.migrate()
        self.assertFalse(answer)
        fake.assert_not_called()
        self.assertEqual(said, '')
        self.config.unlink()
        answer, fake, said = self.migrate()
        self.assertFalse(answer)
        fake.assert_not_called()

    def test_either_old_entry_runs_the_carry_over_with_the_installations_own_python(self):
        for entry in (GOOGLE, CALENDAR):
            with self.subTest(entry['factory']):
                self.selection(TREG, entry)
                answer, fake, said = self.migrate()
                self.assertTrue(answer)
                fake.assert_called_once_with(self.command, env=self.env, cwd=self.root)
                self.assertEqual(said, '')

    def test_a_carry_over_that_fails_or_cannot_start_says_one_fixed_line_and_the_start_goes_on(self):
        self.selection(GOOGLE)
        answer, fake, said = self.migrate(return_value=mock.Mock(returncode=3))
        self.assertTrue(answer)
        self.assertEqual(said.strip(), GOOGLE_CARRY_FAILED)
        answer, fake, said = self.migrate(side_effect=OSError('no such file'))
        self.assertTrue(answer)
        self.assertEqual(said.strip(), GOOGLE_CARRY_FAILED)

    def test_a_selection_that_cannot_be_read_says_the_fixed_line_and_starts_nothing(self):
        for text in ('not json', '[]', json.dumps({'extensions': 'x'})):
            with self.subTest(text):
                self.config.write_text(text)
                answer, fake, said = self.migrate()
                self.assertFalse(answer)
                fake.assert_not_called()
                self.assertEqual(said.strip(), GOOGLE_CARRY_FAILED)
                self.assertEqual(self.config.read_text(), text)

    def fresh_root(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        return Path(temporary.name).resolve()

    def test_an_installation_that_is_already_initialized_is_carried_over_with_the_environment(self):
        root = self.fresh_root()
        instance = root / 'instance'
        (instance / 'operations/context-graph').mkdir(parents=True)
        record = {'state': 'initialized', 'instance_root': str(instance), 'components': {}}
        (instance / 'config').mkdir()
        (instance / 'config/initialization-receipt.json').write_text(json.dumps(record))
        with mock.patch.object(native_launch, 'migrate_treg'), mock.patch.object(native_launch, 'migrate_google') as migrate:
            self.assertEqual(native_launch.initialize(root, self.env), record)
        migrate.assert_called_once_with(root, self.env)

    def test_a_new_installation_is_carried_over_with_the_environment(self):
        root = self.fresh_root()
        instance = root / 'instance'
        record = {'state': 'initialized', 'instance_root': str(instance), 'components': {}}

        def bootstrap(argv, *, env, cwd, log=None):
            (instance / 'config').mkdir(parents=True)
            (instance / 'config/initialization-receipt.json').write_text(json.dumps(record))

        with mock.patch.object(native_launch, 'run', side_effect=bootstrap), \
                mock.patch.object(native_launch, 'migrate_treg'), mock.patch.object(native_launch, 'migrate_google') as migrate:
            self.assertEqual(native_launch.initialize(root, self.env), record)
        migrate.assert_called_once_with(root, self.env)


class CalendarConnectTests(unittest.TestCase):
    """``./qorqbot calendar-connect`` has no Google wheel to import the helper from: it runs it from the folder's code."""

    def test_the_command_puts_the_folders_code_on_the_import_path_and_names_the_instance(self):
        root = Path('/installation')
        command = calendar_connect_command(root, ['--name', 'main', '--google-client', 'client.json'])
        self.assertEqual([str(item) for item in command[:4]], ['/installation/runtime/venv/bin/python', '-I', '-B', '-c'])
        self.assertIn('qorqut_google.calendar_connect', command[4])
        self.assertEqual(Path(command[5]), root / 'runtime/src/qorqut-code/extensions/google/code')
        self.assertEqual(command[6:], ['--name', 'main', '--google-client', 'client.json',
                                       '--config', root / 'instance/config/calendar.json', '--instance-root', root / 'instance'])

    def test_the_command_runs_the_helper_from_the_folder_with_its_own_arguments(self):
        with tempfile.TemporaryDirectory() as directory:
            code = Path(directory) / 'code'
            (code / 'qorqut_google').mkdir(parents=True)
            (code / 'qorqut_google/__init__.py').write_text('')
            report = Path(directory) / 'seen.json'
            (code / 'qorqut_google/calendar_connect.py').write_text(
                'import json, sys\n'
                f'open({str(report)!r}, "w").write(json.dumps(sys.argv[1:]))\n')
            command = [str(item) for item in calendar_connect_command(Path('/installation'), ['--name', 'main'])]
            command[0], command[5] = sys.executable, str(code)
            subprocess.run(command, check=True, cwd=directory)
            self.assertEqual(json.loads(report.read_text()), ['--name', 'main', '--config', '/installation/instance/config/calendar.json',
                                                              '--instance-root', '/installation/instance'])


class NoGoogleWheelTests(unittest.TestCase):
    """A preparation builds no Google wheel: the folder's code is what an installation loads."""

    def test_a_preparation_builds_no_google_wheel_and_carries_the_folder(self):
        preparer = load_prepare_local().Preparer(Path('/no-such-export'), Path('/no-such-output'), False)
        names = {name for name, _ in preparer.wheel_sources()}
        self.assertNotIn('qorqut-google', names)
        repository = Path(__file__).resolve().parents[4]
        self.assertTrue((repository / 'qorqut-code/extensions/google/code/qorqut_google/extension.py').is_file())
        self.assertFalse((repository / 'qorqut-code/extensions/google/pyproject.toml').exists())

    def test_the_flag_that_added_the_wheel_is_gone(self):
        with self.assertRaises(SystemExit):
            with redirect_stderr(io.StringIO()):
                load_prepare_local().main(['--source-root', '/no-such-export', '--output', '/no-such-output', '--with-google'])


if __name__ == '__main__':
    unittest.main()
