"""Telegram came under the extension contract: the launcher no longer selects it, an installation made before is handed to the
app's carry-over by its launcher (the work itself is tested with the app: ``app/tests/test_telegram_carry_over.py``), and the
environment variable that names the old configuration reaches both the carry-over and the service. Its folder is built into
every download like WhatsApp's, so no bundle installs it and the host carries the image decoder it uses.

    python3.12 -m unittest discover -s tools/distribution/tests -v
"""
from contextlib import redirect_stderr
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import native_launch  # noqa: E402
from native_launch import (TELEGRAM_CARRY_FAILED, TELEGRAM_CONFIG_ENV, TELEGRAM_FACTORY,  # noqa: E402
                           migrate_telegram)

CALENDAR = {'factory': 'qorqut_google_calendar.extension:create', 'config': {}}
OLD = {'factory': 'qorqut_telegram.extension:create', 'config': {}}
NAMED = '/home/someone/.config/qorqut/telegram/config.json'
REPOSITORY = Path(__file__).resolve().parents[4]


class NoTelegramSelectionTests(unittest.TestCase):
    """No installation selects Telegram by the launcher any more, whatever an older preparation's receipt says."""

    def test_the_launcher_has_no_telegram_selection_and_the_start_does_not_ask_for_one(self):
        for name in ('select_telegram', 'shipped_telegram'):
            self.assertFalse(hasattr(native_launch, name), name)
        start = Path(native_launch.__file__).read_text()
        for text in ('select_telegram', 'shipped_telegram', 'initial-extensions'):
            self.assertNotIn(text, start)

    def test_the_old_factory_stays_known_to_the_update_step_because_the_carry_over_takes_it_out(self):
        self.assertEqual(TELEGRAM_FACTORY, 'qorqut_telegram.extension:create')
        self.assertIn(TELEGRAM_FACTORY, native_launch.BUNDLED_FACTORIES)
        update = (Path(native_launch.__file__).parent / 'native_update.py').read_text()
        self.assertIn('launcher.TELEGRAM_FACTORY', update)
        # The app's own update check reads the selection as it will be after the carry-over, so its view drops the entry too.
        legacy = (REPOSITORY / 'qorqut-code/app/qorqut/bootstrap/legacy_selection.py').read_text()
        self.assertIn("'qorqut_telegram.extension:create'", legacy)

    def test_the_environment_variable_that_names_the_old_configuration_reaches_the_service(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        (root / 'runtime').mkdir()
        with mock.patch.dict(os.environ, {TELEGRAM_CONFIG_ENV: NAMED, 'QORQUT_DASH_TOKEN': 'not-a-real-token'}):
            env = native_launch.environment(root, root / 'home')
        self.assertEqual(env.get(TELEGRAM_CONFIG_ENV), NAMED)
        self.assertNotIn('QORQUT_DASH_TOKEN', env)


class TelegramLauncherTests(unittest.TestCase):
    """The launcher keeps the cheap part only: it finds out whether there is anything to carry and, if so, runs the app's
    carry-over with the installation's own Python and the environment that names the old configuration. ``subprocess.run`` is a
    fake here: nothing is started."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.instance = self.root / 'instance'
        (self.instance / 'config').mkdir(parents=True)
        (self.instance / 'private').mkdir()
        self.config = self.instance / 'config/extensions.json'
        self.env = {'PATH': '/usr/bin', 'QORQUT_TIMEZONE': 'UTC'}
        self.command = [self.root / 'runtime/venv/bin/python', '-I', '-B', '-m', 'qorqut.bootstrap.telegram_carry_over',
                        '--instance-root', self.instance]

    def selection(self, *entries):
        self.config.write_text(json.dumps({'extensions': list(entries)}))

    def migrate(self, env=None, **options):
        """(the answer, the fake ``subprocess.run``, what went to standard error)."""
        errors = io.StringIO()
        options.setdefault('return_value', mock.Mock(returncode=0))
        with mock.patch.object(native_launch.subprocess, 'run', **options) as fake, redirect_stderr(errors):
            answer = migrate_telegram(self.root, self.env if env is None else env)
        return answer, fake, errors.getvalue()

    def named(self):
        return {**self.env, TELEGRAM_CONFIG_ENV: NAMED}

    def test_nothing_to_carry_starts_nothing(self):
        no_selection = self.migrate()
        self.selection(CALENDAR)
        no_old_entry_and_nothing_named = self.migrate()
        # The owner disconnected Telegram: its configuration is gone from the private folder while the environment line still
        # names the old file. No old entry is selected, so nothing is carried back and nothing is said.
        disconnected = self.migrate(env=self.named())
        for answer, fake, said in (no_selection, no_old_entry_and_nothing_named, disconnected):
            self.assertFalse(answer)
            fake.assert_not_called()
            self.assertEqual(said, '')
        self.assertFalse((self.instance / 'private/extensions/telegram').exists())

    def test_an_old_entry_runs_exactly_the_carry_over_with_the_environment(self):
        self.selection(CALENDAR, OLD)
        answer, fake, said = self.migrate(env=self.named())
        self.assertTrue(answer)
        fake.assert_called_once_with(self.command, env=self.named(), cwd=self.root)
        self.assertEqual(said, '')

    def test_an_old_entry_alone_runs_it_without_a_named_configuration(self):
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
        self.assertEqual(said, TELEGRAM_CARRY_FAILED + '\n')

    def test_a_program_that_cannot_be_started_says_the_fixed_line_and_the_start_goes_on(self):
        self.selection(CALENDAR, OLD)
        answer, fake, said = self.migrate(side_effect=FileNotFoundError(2, 'No such file or directory'))
        self.assertTrue(answer)
        fake.assert_called_once()
        self.assertEqual(said, TELEGRAM_CARRY_FAILED + '\n')

    def test_a_selection_that_cannot_be_read_is_said_and_starts_nothing(self):
        for text in ('not json', '[]', '{"extensions": 5}'):
            with self.subTest(text=text):
                self.config.write_text(text)
                answer, fake, said = self.migrate()
                self.assertFalse(answer)
                fake.assert_not_called()
                self.assertEqual(said.strip(), TELEGRAM_CARRY_FAILED)
                self.assertEqual(self.config.read_text(), text)

    def test_the_line_names_no_path(self):
        self.assertNotIn('/', TELEGRAM_CARRY_FAILED)
        self.assertEqual(TELEGRAM_CARRY_FAILED, "Telegram's old set-up could not be fully carried over; what was left in "
                                                "place is tried again at the next start.")

    def fresh_root(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        return Path(temporary.name).resolve()

    def test_an_installation_that_is_already_initialized_is_carried_over_beside_whatsapp(self):
        root = self.fresh_root()
        instance = root / 'instance'
        (instance / 'operations/context-graph').mkdir(parents=True)
        record = {'state': 'initialized', 'instance_root': str(instance), 'components': {}}
        (instance / 'config').mkdir()
        (instance / 'config/initialization-receipt.json').write_text(json.dumps(record))
        with mock.patch.object(native_launch, 'migrate_treg') as treg, \
                mock.patch.object(native_launch, 'migrate_whatsapp') as whatsapp, \
                mock.patch.object(native_launch, 'migrate_telegram') as migrate:
            self.assertEqual(native_launch.initialize(root, self.env), record)
        migrate.assert_called_once_with(root, self.env)
        whatsapp.assert_called_once_with(root, self.env)
        treg.assert_called_once_with(root, self.env)

    def test_a_new_installation_is_carried_over_beside_whatsapp(self):
        root = self.fresh_root()
        instance = root / 'instance'
        record = {'state': 'initialized', 'instance_root': str(instance), 'components': {}}

        def bootstrap(argv, *, env, cwd, log=None):
            (instance / 'config').mkdir(parents=True)
            (instance / 'config/initialization-receipt.json').write_text(json.dumps(record))

        with mock.patch.object(native_launch, 'run', side_effect=bootstrap), \
                mock.patch.object(native_launch, 'migrate_treg'), \
                mock.patch.object(native_launch, 'migrate_whatsapp'), \
                mock.patch.object(native_launch, 'migrate_telegram') as migrate:
            self.assertEqual(native_launch.initialize(root, self.env), record)
        migrate.assert_called_once_with(root, self.env)


class BuiltInFolderTests(unittest.TestCase):
    """Telegram ships like WhatsApp: its whole folder travels with the source copy and no bundle installs it."""

    def test_the_bundle_installer_has_no_extension_left_to_install(self):
        spec = importlib.util.spec_from_file_location('native_extension_for_telegram',
                                                     Path(native_launch.__file__).parent / 'native_extension.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.assertEqual(module.FACTORIES, {})
        with self.assertRaises(ValueError):
            module.manifest({'format': 1, 'id': 'telegram', 'version': '1.0.0', 'factory': TELEGRAM_FACTORY,
                             'wheels': [{'filename': 'x.whl', 'sha256': '0' * 64}]})

    def test_the_folder_is_carried_by_the_runtime_source_like_whatsapp_and_its_files_exist(self):
        import runtime_source
        assets = runtime_source.REQUIRED_RUNTIME_ASSETS['telegram']
        self.assertEqual(set(assets), {'qorqut-code/extensions/telegram/extension.yaml',
                                       'qorqut-code/extensions/telegram/code/qorqut_telegram/extension.py',
                                       'qorqut-code/extensions/telegram/plugin/instructions/setup.md',
                                       'qorqut-code/extensions/telegram/LICENSE'})
        self.assertEqual([path for path in assets if not (REPOSITORY / path).is_file()], [])
        self.assertTrue(runtime_source.extension_folder_project(
            REPOSITORY, 'qorqut-code/extensions/telegram/code/pyproject.toml'))

    def test_the_download_no_longer_leaves_the_telegram_folder_out(self):
        import runtime_source
        self.assertFalse(hasattr(runtime_source, 'HOST_OPTIONAL_EXTENSIONS'))
        self.assertNotIn('telegram', {family for family, _ in runtime_source.EXCLUDED_FAMILIES})
        self.assertNotIn('qorqut_telegram', runtime_source.EXCLUDED_IMPORT_ROOTS)
        self.assertNotIn('telegram', runtime_source.PAYLOAD_GROUPS)
        for path in ('qorqut-code/extensions/telegram/code/qorqut_telegram/extension.py',
                     'qorqut-code/extensions/telegram/plugin/instructions/setup.md'):
            self.assertIsNone(runtime_source.payload_group(path, packaged=True), path)
            self.assertIsNone(runtime_source.exclusion('qorqut-code', path[len('qorqut-code/'):]), path)

    def test_the_host_carries_the_image_decoder_the_extension_validates_with(self):
        constraints = (REPOSITORY / 'qorqut-code/app/service-constraints.txt').read_text().splitlines()
        self.assertIn('Pillow==12.3.0', constraints)
        project = (REPOSITORY / 'qorqut-code/app/pyproject.toml').read_text()
        self.assertIn('"Pillow>=12,<13"', project)


if __name__ == '__main__':
    unittest.main()