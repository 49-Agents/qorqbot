"""An installation made before treg came under the extension contract is handed to the app's carry-over by its launcher
(the work itself is tested with the app: ``app/tests/test_treg_carry_over.py``), and the new runtime carries no
``qorqut_treg`` package beside the folder's code.

    python3.12 -m unittest discover -s tools/distribution/tests -v
"""
from contextlib import redirect_stderr
import importlib.util
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import native_launch  # noqa: E402
from native_launch import TREG_CARRY_FAILED, TREG_FACTORY, migrate_treg  # noqa: E402

CALENDAR = {'factory': 'qorqut_google_calendar.extension:create', 'config': {}}
PREPARE_LOCAL = Path(__file__).resolve().parents[2] / 'prepare-local.py'


def load_prepare_local():
    spec = importlib.util.spec_from_file_location('prepare_local', PREPARE_LOCAL)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TregLauncherTests(unittest.TestCase):
    """The launcher keeps the cheap part only: it finds out whether there is anything to carry and, if so, runs the
    app's carry-over with the installation's own Python. ``subprocess.run`` is a fake here: nothing is started."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.instance = self.root / 'instance'
        (self.instance / 'config').mkdir(parents=True)
        self.config = self.instance / 'config/extensions.json'
        self.key_file = self.instance / 'config/treg-key'
        self.env = {'PATH': '/usr/bin', 'QORQUT_TIMEZONE': 'UTC'}
        self.command = [self.root / 'runtime/venv/bin/python', '-I', '-B', '-m', 'qorqut.bootstrap.treg_carry_over',
                        '--instance-root', self.instance]

    def selection(self, *entries):
        self.config.write_text(json.dumps({'extensions': list(entries)}))

    def migrate(self, **options):
        """(the answer, the fake ``subprocess.run``, what went to standard error)."""
        errors = io.StringIO()
        options.setdefault('return_value', mock.Mock(returncode=0))
        with mock.patch.object(native_launch.subprocess, 'run', **options) as fake, redirect_stderr(errors):
            answer = migrate_treg(self.root, self.env)
        return answer, fake, errors.getvalue()

    def test_nothing_to_carry_starts_nothing(self):
        no_selection = self.migrate()
        self.selection(CALENDAR)
        no_old_entry_and_no_key_file = self.migrate()
        for answer, fake, said in (no_selection, no_old_entry_and_no_key_file):
            self.assertFalse(answer)
            fake.assert_not_called()
            self.assertEqual(said, '')

    def test_an_old_entry_runs_exactly_the_carry_over_with_the_installations_own_python(self):
        self.selection(CALENDAR, {'factory': TREG_FACTORY, 'config': {}})
        answer, fake, said = self.migrate()
        self.assertTrue(answer)
        fake.assert_called_once_with(self.command, env=self.env, cwd=self.root)
        self.assertEqual(said, '')

    def test_a_key_file_alone_runs_it_too(self):
        self.selection(CALENDAR)
        self.key_file.write_bytes(b'whatever\n')
        answer, fake, said = self.migrate()
        self.assertTrue(answer)
        fake.assert_called_once_with(self.command, env=self.env, cwd=self.root)
        self.assertEqual(said, '')

    def test_a_non_zero_exit_says_the_fixed_line_and_the_start_goes_on(self):
        self.selection(CALENDAR, {'factory': TREG_FACTORY, 'config': {}})
        answer, fake, said = self.migrate(return_value=mock.Mock(returncode=1))
        self.assertTrue(answer)
        fake.assert_called_once()
        self.assertEqual(said, TREG_CARRY_FAILED + '\n')

    def test_a_program_that_cannot_be_started_says_the_fixed_line_and_the_start_goes_on(self):
        self.selection(CALENDAR, {'factory': TREG_FACTORY, 'config': {}})
        answer, fake, said = self.migrate(side_effect=FileNotFoundError(2, 'No such file or directory'))
        self.assertTrue(answer)
        fake.assert_called_once()
        self.assertEqual(said, TREG_CARRY_FAILED + '\n')

    def test_a_selection_that_cannot_be_read_is_said_and_starts_nothing(self):
        for text in ('not json', '[]', '{"extensions": 5}'):
            with self.subTest(text=text):
                self.config.write_text(text)
                answer, fake, said = self.migrate()
                self.assertFalse(answer)
                fake.assert_not_called()
                self.assertEqual(said.strip(), TREG_CARRY_FAILED)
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
        with mock.patch.object(native_launch, 'migrate_treg') as migrate:
            self.assertEqual(native_launch.initialize(root, self.env), record)
        migrate.assert_called_once_with(root, self.env)

    def test_an_existing_instance_is_checked_without_migration(self):
        root = self.fresh_root()
        instance = root / 'instance'
        (instance / 'config').mkdir(parents=True)
        receipt = instance / 'config/initialization-receipt.json'
        record = {'state': 'initialized', 'instance_root': str(instance), 'components': {}}
        receipt.write_text(json.dumps(record))
        before = receipt.read_bytes()
        with mock.patch.object(native_launch, 'ensure_context_repository') as context, \
                mock.patch.object(native_launch, 'migrate_treg') as migrate:
            native_launch.initialize_check(root, self.env)
        context.assert_not_called()
        migrate.assert_not_called()
        self.assertEqual(receipt.read_bytes(), before)
        self.assertFalse((instance / 'operations').exists())

    def test_existing_instance_migration_keeps_context_before_treg(self):
        root = self.fresh_root()
        instance = root / 'instance'
        (instance / 'config').mkdir(parents=True)
        record = {'state': 'initialized', 'instance_root': str(instance), 'components': {}}
        (instance / 'config/initialization-receipt.json').write_text(json.dumps(record))
        order = []
        with mock.patch.object(native_launch, 'ensure_context_repository',
                               side_effect=lambda *args: order.append(('context', args))), \
                mock.patch.object(native_launch, 'migrate_treg',
                                  side_effect=lambda *args: order.append(('treg', args))):
            native_launch.migrate_instance(root, self.env)
        self.assertEqual(order, [('context', (root, self.env, record)), ('treg', (root, self.env))])

    def test_a_new_installation_is_carried_over_with_the_environment(self):
        root = self.fresh_root()
        instance = root / 'instance'
        record = {'state': 'initialized', 'instance_root': str(instance), 'components': {}}

        def bootstrap(argv, *, env, cwd, log=None):
            (instance / 'config').mkdir(parents=True)
            (instance / 'config/initialization-receipt.json').write_text(json.dumps(record))

        with mock.patch.object(native_launch, 'run', side_effect=bootstrap), \
                mock.patch.object(native_launch, 'migrate_treg') as migrate:
            self.assertEqual(native_launch.initialize(root, self.env), record)
        migrate.assert_called_once_with(root, self.env)


class NoTregWheelTests(unittest.TestCase):
    """A preparation builds no treg wheel: the folder's code is what an installation loads. An update's switch replaces
    the whole runtime, its Python environment included, as the contract's section 15 says."""

    def test_a_preparation_builds_no_treg_wheel_and_carries_the_folder(self):
        preparer = load_prepare_local().Preparer(Path('/no-such-export'), Path('/no-such-output'), False)
        names = {name for name, _ in preparer.wheel_sources()}
        self.assertNotIn('qorqut-treg', names)
        repository = Path(__file__).resolve().parents[4]
        self.assertTrue((repository / 'qorqut-code/extensions/treg/code/qorqut_treg/extension.py').is_file())



if __name__ == '__main__':
    unittest.main()
