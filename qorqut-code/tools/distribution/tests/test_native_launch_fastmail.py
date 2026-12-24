"""Fastmail came under the extension contract: the launcher no longer selects it, an installation made before is handed to the
app's carry-over by its launcher (the work itself is tested with the app: ``app/tests/test_fastmail_carry_over.py``), and a
preparation builds no ``qorqut-fastmail`` wheel and no separate email-engine environment but carries the extension's folder.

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
from native_launch import FASTMAIL_CARRY_FAILED, FASTMAIL_FACTORY, migrate_fastmail  # noqa: E402

CALENDAR = {'factory': 'qorqut_google_calendar.extension:create', 'config': {}}
OLD = {'factory': FASTMAIL_FACTORY, 'config': {'engine_url': 'http://127.0.0.1:8787', 'admin_token_file': '/instance/private/token'}}
PREPARE_LOCAL = Path(__file__).resolve().parents[2] / 'prepare-local.py'
REPOSITORY = Path(__file__).resolve().parents[4]


def load_prepare_local():
    spec = importlib.util.spec_from_file_location('prepare_local', PREPARE_LOCAL)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class NoSelectionTests(unittest.TestCase):
    """No installation has Fastmail selected by the launcher or by a bundle any more."""

    def test_the_launcher_has_no_fastmail_selection_and_the_start_does_not_ask_for_one(self):
        self.assertFalse(hasattr(native_launch, 'select_fastmail'))
        start = Path(native_launch.__file__).read_text()
        self.assertNotIn('select_fastmail', start)
        self.assertNotIn("select_bundled(root, 'fastmail'", start)

    def test_the_old_factory_stays_known_to_the_update_check_because_the_carry_over_takes_it_out(self):
        self.assertEqual(FASTMAIL_FACTORY, 'qorqut_fastmail.extension:create')
        self.assertIn(FASTMAIL_FACTORY, native_launch.BUNDLED_FACTORIES)

    def test_the_update_accepts_an_installation_that_still_selects_the_old_entry(self):
        source = (Path(native_launch.__file__).parent / 'native_update.py').read_text()
        self.assertIn('launcher.FASTMAIL_FACTORY', source)

    def test_the_bundle_installer_has_no_extension_left_to_install(self):
        spec = importlib.util.spec_from_file_location('native_extension_for_fastmail', Path(native_launch.__file__).parent / 'native_extension.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.assertEqual(module.FACTORIES, {})
        with self.assertRaises(ValueError):
            module.manifest({'format': 1, 'id': 'fastmail', 'version': '1.0', 'factory': FASTMAIL_FACTORY,
                             'wheels': [{'filename': 'x.whl', 'sha256': '0' * 64}]})


class FastmailLauncherTests(unittest.TestCase):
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
        self.command = [self.root / 'runtime/venv/bin/python', '-I', '-B', '-m', 'qorqut.bootstrap.fastmail_carry_over',
                        '--instance-root', self.instance]

    def selection(self, *entries):
        self.config.write_text(json.dumps({'extensions': list(entries)}))

    def migrate(self, **options):
        """(the answer, the fake ``subprocess.run``, what went to standard error)."""
        errors = io.StringIO()
        options.setdefault('return_value', mock.Mock(returncode=0))
        with mock.patch.object(native_launch.subprocess, 'run', **options) as fake, redirect_stderr(errors):
            answer = migrate_fastmail(self.root, self.env)
        return answer, fake, errors.getvalue()

    def test_nothing_to_carry_starts_nothing(self):
        no_selection = self.migrate()
        self.selection(CALENDAR)
        no_old_entry = self.migrate()
        for answer, fake, said in (no_selection, no_old_entry):
            self.assertFalse(answer)
            fake.assert_not_called()
            self.assertEqual(said, '')

    def test_an_old_entry_runs_exactly_the_carry_over_with_the_installations_own_python(self):
        self.selection(CALENDAR, OLD)
        answer, fake, said = self.migrate()
        self.assertTrue(answer)
        fake.assert_called_once_with(self.command, env=self.env, cwd=self.root)
        self.assertEqual(said, '')

    def test_a_non_zero_exit_says_the_fixed_line_and_the_start_goes_on(self):
        self.selection(CALENDAR, OLD)
        answer, fake, said = self.migrate(return_value=mock.Mock(returncode=1))
        self.assertTrue(answer)
        fake.assert_called_once()
        self.assertEqual(said, FASTMAIL_CARRY_FAILED + '\n')

    def test_a_program_that_cannot_be_started_says_the_fixed_line_and_the_start_goes_on(self):
        self.selection(CALENDAR, OLD)
        answer, fake, said = self.migrate(side_effect=FileNotFoundError(2, 'No such file or directory'))
        self.assertTrue(answer)
        fake.assert_called_once()
        self.assertEqual(said, FASTMAIL_CARRY_FAILED + '\n')

    def test_a_selection_that_cannot_be_read_is_said_and_starts_nothing(self):
        for text in ('not json', '[]', '{"extensions": 5}'):
            with self.subTest(text=text):
                self.config.write_text(text)
                answer, fake, said = self.migrate()
                self.assertFalse(answer)
                fake.assert_not_called()
                self.assertEqual(said.strip(), FASTMAIL_CARRY_FAILED)
                self.assertEqual(self.config.read_text(), text)

    def test_the_line_names_no_token_and_no_path(self):
        self.assertNotIn('/', FASTMAIL_CARRY_FAILED)
        self.assertIn('Fastmail', FASTMAIL_CARRY_FAILED)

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
        with mock.patch.object(native_launch, 'migrate_treg') as treg, mock.patch.object(native_launch, 'migrate_fastmail') as migrate:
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
                mock.patch.object(native_launch, 'migrate_fastmail') as migrate:
            self.assertEqual(native_launch.initialize(root, self.env), record)
        migrate.assert_called_once_with(root, self.env)
        treg.assert_called_once_with(root, self.env)

    def test_the_migration_of_an_instance_runs_it_after_google_and_before_the_record_is_answered(self):
        order = []
        names = ('migrate_treg', 'migrate_openrouter', 'migrate_slack', 'migrate_whatsapp', 'migrate_google', 'migrate_fastmail')
        patches = [mock.patch.object(native_launch, name, side_effect=lambda root, env, name=name: order.append(name)) for name in names]
        record = {'state': 'initialized'}
        with mock.patch.object(native_launch, 'initialize_check', return_value=record), \
                mock.patch.object(native_launch, 'ensure_context_repository'):
            for patch in patches:
                patch.start()
                self.addCleanup(patch.stop)
            self.assertEqual(native_launch.migrate_instance(self.root, self.env), record)
        self.assertEqual(order, list(names))


class NoFastmailWheelTests(unittest.TestCase):
    """A preparation builds no Fastmail wheel and no engine environment of its own: the folder's code is what an installation
    loads, and the engine every installation runs is the built-in one."""

    def test_a_preparation_builds_no_fastmail_wheel_has_no_flag_for_it_and_records_no_selection_of_it(self):
        prepare = load_prepare_local()
        with self.assertRaises(TypeError):
            prepare.Preparer(Path('/no-such-export'), Path('/no-such-output'), False, fastmail=True)
        preparer = prepare.Preparer(Path('/no-such-export'), Path('/no-such-output'), False)
        names = {name for name, _ in preparer.wheel_sources()}
        self.assertNotIn('qorqut-fastmail', names)
        self.assertEqual({'email-engine'} & names, {'email-engine'})
        for gone in ('FASTMAIL_BRIDGE', 'REQUIRED_FASTMAIL'):
            self.assertFalse(hasattr(prepare, gone), gone)
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            prepare.main(['--source-root', '/no-such-export', '--output', '/no-such-output', '--with-fastmail'])
        source = PREPARE_LOCAL.read_text()
        self.assertNotIn('email-engine-venv"', source.split('def main')[0].split('class Preparer')[1], 'no engine environment is made')

    def test_the_export_has_no_fastmail_option_and_no_fastmail_component(self):
        spec = importlib.util.spec_from_file_location('export_unified_for_fastmail', REPOSITORY / 'qorqut-code/tools/export-unified.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.assertFalse(hasattr(module, 'FASTMAIL'))
        self.assertNotIn('qorqut-fastmail', module.CORE)
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            module.main(['--repository', '/x', '--commit', '0' * 40, '--with-fastmail', '--check-only'])

    def test_the_folder_is_carried_by_the_runtime_source_like_treg_and_its_files_exist(self):
        import runtime_source
        assets = runtime_source.REQUIRED_RUNTIME_ASSETS['fastmail']
        self.assertEqual(set(assets), {'qorqut-code/extensions/fastmail/extension.yaml',
                                       'qorqut-code/extensions/fastmail/code/qorqut_fastmail/extension.py',
                                       'qorqut-code/extensions/fastmail/plugin/skills/fastmail/SKILL.md',
                                       'qorqut-code/extensions/fastmail/LICENSE'})
        self.assertEqual([path for path in assets if not (REPOSITORY / path).is_file()], [])
        self.assertTrue(runtime_source.extension_folder_project(REPOSITORY, 'qorqut-code/extensions/fastmail/code/pyproject.toml'))

    def test_the_download_no_longer_leaves_the_fastmail_folder_out(self):
        import runtime_source
        # No extension folder is an optional package any more: Telegram, the last one, ships like this folder now.
        self.assertFalse(hasattr(runtime_source, 'HOST_OPTIONAL_EXTENSIONS'))
        self.assertNotIn('fastmail', {family for family, _ in runtime_source.EXCLUDED_FAMILIES})
        self.assertNotIn('qorqut_fastmail', runtime_source.EXCLUDED_IMPORT_ROOTS)
        self.assertNotIn('fastmail', runtime_source.PAYLOAD_GROUPS)
        for path in ('qorqut-code/extensions/fastmail/code/qorqut_fastmail/extension.py',
                     'qorqut-code/extensions/fastmail/plugin/skills/fastmail/SKILL.md'):
            self.assertIsNone(runtime_source.payload_group(path, packaged=True), path)
            self.assertIsNone(runtime_source.exclusion('qorqut-code', path[len('qorqut-code/'):]), path)

    def test_the_host_carries_the_calendar_parser_the_extension_needs(self):
        constraints = (REPOSITORY / 'qorqut-code/app/service-constraints.txt').read_text().splitlines()
        self.assertIn('icalendar==7.3.0', constraints)
        self.assertIn('python-dateutil==4.0.0', constraints)
        project = (REPOSITORY / 'qorqut-code/app/pyproject.toml').read_text()
        self.assertIn('"icalendar>=7.2,<8"', project)
        self.assertFalse((REPOSITORY / 'qorqut-code/extensions/fastmail/code/constraints.txt').exists())

    def test_an_older_receipt_with_the_fastmail_wheel_is_still_read_by_the_host_check(self):
        check = importlib.util.spec_from_file_location('check_installed_host', REPOSITORY / 'qorqut-code/app/tools/check_installed_host.py')
        module = importlib.util.module_from_spec(check)
        check.loader.exec_module(module)
        # Older preparations recorded ``selection.fastmail``, carried its wheel and made an email-engine environment: all stay readable.
        self.assertEqual(module.SELECTED_WHEELS['fastmail'], ('qorqut-fastmail',))
        self.assertEqual(module.SELECTED_ENVIRONMENTS['fastmail'], 'email-engine-venv')


if __name__ == '__main__':
    unittest.main()
