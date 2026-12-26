"""OpenRouter came under the extension contract: the launcher no longer selects it, an installation made before is handed to
the app's carry-over by its launcher (the work itself is tested with the app: ``app/tests/test_openrouter_carry_over.py``),
and a preparation builds no ``qorqut-openrouter`` wheel but carries the extension's folder.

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
from native_launch import OPENROUTER_CARRY_FAILED, OPENROUTER_FACTORY, migrate_openrouter  # noqa: E402

CALENDAR = {'factory': 'qorqut_google_calendar.extension:create', 'config': {}}
PREPARE_LOCAL = Path(__file__).resolve().parents[2] / 'prepare-local.py'
REPOSITORY = Path(__file__).resolve().parents[4]


def load_prepare_local():
    spec = importlib.util.spec_from_file_location('prepare_local', PREPARE_LOCAL)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class NoSelectionTests(unittest.TestCase):
    """No installation has OpenRouter selected by the launcher any more, whatever an older preparation's receipt says."""

    def test_the_launcher_has_no_openrouter_selection_and_the_start_does_not_ask_for_one(self):
        self.assertFalse(hasattr(native_launch, 'select_openrouter'))
        start = Path(native_launch.__file__).read_text()
        self.assertNotIn("select_openrouter", start)

    def test_an_older_receipt_that_says_openrouter_adds_no_entry(self):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__('shutil').rmtree(root, ignore_errors=True))
        (root / 'runtime').mkdir()
        (root / 'instance/config').mkdir(parents=True)
        (root / 'runtime/PREPARATION-RECEIPT.json').write_text(json.dumps({'selection': {'openrouter': True, 'google': True}}))
        config = root / 'instance/config/extensions.json'
        config.write_text(json.dumps({'extensions': [CALENDAR]}))
        # The launcher makes no selection at all any more, so nothing it does adds an entry.
        self.assertEqual([item for item in dir(native_launch) if item.startswith('select_')], [])
        factories = [item['factory'] for item in json.loads(config.read_text())['extensions']]
        self.assertNotIn(OPENROUTER_FACTORY, factories)

    def test_the_old_factory_stays_known_to_the_update_check_because_the_carry_over_takes_it_out(self):
        self.assertEqual(OPENROUTER_FACTORY, 'qorqut_openrouter.extension:create')
        self.assertIn(OPENROUTER_FACTORY, native_launch.BUNDLED_FACTORIES)


class OpenRouterLauncherTests(unittest.TestCase):
    """The launcher keeps the cheap part only: it finds out whether there is anything to carry and, if so, runs the app's
    carry-over with the installation's own Python. ``subprocess.run`` is a fake here: nothing is started."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.instance = self.root / 'instance'
        (self.instance / 'config').mkdir(parents=True)
        self.config = self.instance / 'config/extensions.json'
        self.key_file = self.instance / 'config/openrouter-key'
        self.env = {'PATH': '/usr/bin', 'QORQUT_TIMEZONE': 'UTC'}
        self.command = [self.root / 'runtime/venv/bin/python', '-I', '-B', '-m', 'qorqut.bootstrap.openrouter_carry_over',
                        '--instance-root', self.instance]

    def selection(self, *entries):
        self.config.write_text(json.dumps({'extensions': list(entries)}))

    def migrate(self, **options):
        """(the answer, the fake ``subprocess.run``, what went to standard error)."""
        errors = io.StringIO()
        options.setdefault('return_value', mock.Mock(returncode=0))
        with mock.patch.object(native_launch.subprocess, 'run', **options) as fake, redirect_stderr(errors):
            answer = migrate_openrouter(self.root, self.env)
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
        self.selection(CALENDAR, {'factory': OPENROUTER_FACTORY, 'config': {}})
        answer, fake, said = self.migrate()
        self.assertTrue(answer)
        fake.assert_called_once_with(self.command, env=self.env, cwd=self.root)
        self.assertEqual(said, '')

    def test_an_old_entry_with_its_own_model_is_carried_too(self):
        self.selection(CALENDAR, {'factory': OPENROUTER_FACTORY, 'config': {'transcription_model': 'openai/whisper-1'}})
        answer, fake, said = self.migrate()
        self.assertTrue(answer)
        fake.assert_called_once_with(self.command, env=self.env, cwd=self.root)

    def test_a_key_file_alone_runs_it_too(self):
        self.selection(CALENDAR)
        self.key_file.write_bytes(b'whatever\n')
        answer, fake, said = self.migrate()
        self.assertTrue(answer)
        fake.assert_called_once_with(self.command, env=self.env, cwd=self.root)
        self.assertEqual(said, '')

    def test_a_non_zero_exit_says_the_fixed_line_and_the_start_goes_on(self):
        self.selection(CALENDAR, {'factory': OPENROUTER_FACTORY, 'config': {}})
        answer, fake, said = self.migrate(return_value=mock.Mock(returncode=1))
        self.assertTrue(answer)
        fake.assert_called_once()
        self.assertEqual(said, OPENROUTER_CARRY_FAILED + '\n')

    def test_a_program_that_cannot_be_started_says_the_fixed_line_and_the_start_goes_on(self):
        self.selection(CALENDAR, {'factory': OPENROUTER_FACTORY, 'config': {}})
        answer, fake, said = self.migrate(side_effect=FileNotFoundError(2, 'No such file or directory'))
        self.assertTrue(answer)
        fake.assert_called_once()
        self.assertEqual(said, OPENROUTER_CARRY_FAILED + '\n')

    def test_a_selection_that_cannot_be_read_is_said_and_starts_nothing(self):
        for text in ('not json', '[]', '{"extensions": 5}'):
            with self.subTest(text=text):
                self.config.write_text(text)
                answer, fake, said = self.migrate()
                self.assertFalse(answer)
                fake.assert_not_called()
                self.assertEqual(said.strip(), OPENROUTER_CARRY_FAILED)
                self.assertEqual(self.config.read_text(), text)

    def test_the_line_names_no_key_and_no_path(self):
        self.assertNotIn('/', OPENROUTER_CARRY_FAILED)
        self.assertIn('OpenRouter', OPENROUTER_CARRY_FAILED)

    def fresh_root(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        return Path(temporary.name).resolve()

    def test_an_installation_that_is_already_initialized_is_carried_over_with_the_environment_beside_treg(self):
        root = self.fresh_root()
        instance = root / 'instance'
        (instance / 'operations/context-graph').mkdir(parents=True)
        record = {'state': 'initialized', 'instance_root': str(instance), 'components': {}}
        (instance / 'config').mkdir()
        (instance / 'config/initialization-receipt.json').write_text(json.dumps(record))
        with mock.patch.object(native_launch, 'migrate_treg') as treg, mock.patch.object(native_launch, 'migrate_openrouter') as migrate:
            self.assertEqual(native_launch.initialize(root, self.env), record)
        migrate.assert_called_once_with(root, self.env)
        treg.assert_called_once_with(root, self.env)

    def test_a_new_installation_is_carried_over_with_the_environment_beside_treg(self):
        root = self.fresh_root()
        instance = root / 'instance'
        record = {'state': 'initialized', 'instance_root': str(instance), 'components': {}}

        def bootstrap(argv, *, env, cwd, log=None):
            (instance / 'config').mkdir(parents=True)
            (instance / 'config/initialization-receipt.json').write_text(json.dumps(record))

        with mock.patch.object(native_launch, 'run', side_effect=bootstrap), \
                mock.patch.object(native_launch, 'migrate_treg') as treg, \
                mock.patch.object(native_launch, 'migrate_openrouter') as migrate:
            self.assertEqual(native_launch.initialize(root, self.env), record)
        migrate.assert_called_once_with(root, self.env)
        treg.assert_called_once_with(root, self.env)


class NoOpenRouterWheelTests(unittest.TestCase):
    """A preparation builds no OpenRouter wheel: the folder's code is what an installation loads. An update's switch replaces
    the whole runtime, its Python environment included, as the contract's section 15 says."""

    def test_a_preparation_builds_no_openrouter_wheel_and_has_no_flag_for_it(self):
        prepare = load_prepare_local()
        with self.assertRaises(TypeError):
            prepare.Preparer(Path('/no-such-export'), Path('/no-such-output'), False, openrouter=True)
        preparer = prepare.Preparer(Path('/no-such-export'), Path('/no-such-output'), False)
        names = {name for name, _ in preparer.wheel_sources()}
        self.assertNotIn('qorqut-openrouter', names)
        self.assertFalse(hasattr(prepare, 'OPENROUTER'))
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            prepare.main(['--source-root', '/no-such-export', '--output', '/no-such-output', '--with-openrouter'])

    def test_the_folder_is_carried_by_the_runtime_source_like_treg_and_its_files_exist(self):
        import runtime_source
        assets = runtime_source.REQUIRED_RUNTIME_ASSETS['openrouter']
        self.assertEqual(set(assets), {'qorqut-code/extensions/openrouter/extension.yaml',
                                       'qorqut-code/extensions/openrouter/code/qorqut_openrouter/extension.py',
                                       'qorqut-code/extensions/openrouter/plugin/skills/openrouter/SKILL.md',
                                       'qorqut-code/extensions/openrouter/LICENSE'})
        self.assertEqual([path for path in assets if not (REPOSITORY / path).is_file()], [])
        # Its code/pyproject.toml is no project to build a wheel from.
        self.assertTrue(runtime_source.extension_folder_project(REPOSITORY, 'qorqut-code/extensions/openrouter/code/pyproject.toml'))

    def test_an_older_receipt_with_the_openrouter_wheel_is_still_read_by_the_host_check(self):
        check = importlib.util.spec_from_file_location('check_installed_host', REPOSITORY / 'qorqut-code/app/tools/check_installed_host.py')
        module = importlib.util.module_from_spec(check)
        check.loader.exec_module(module)
        # Older preparations recorded ``selection.openrouter`` and carried its wheel: both stay readable.
        self.assertEqual(module.SELECTED_WHEELS['openrouter'], ('qorqut-openrouter',))


if __name__ == '__main__':
    unittest.main()
