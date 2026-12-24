"""WhatsApp came under the extension contract: the launcher no longer selects it, an installation made before is handed to
the app's carry-over by its launcher (the work itself is tested with the app: ``app/tests/test_whatsapp_carry_over.py``),
and a preparation installs no ``qorqut-whatsapp`` wheel but carries the extension's folder with its helper.

    python3.12 -m unittest discover -s tools/distribution/tests -v
"""
from contextlib import redirect_stderr
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import native_launch  # noqa: E402
from native_launch import WHATSAPP_CARRY_FAILED, WHATSAPP_FACTORY, migrate_whatsapp  # noqa: E402

CALENDAR = {'factory': 'qorqut_google_calendar.extension:create', 'config': {}}
REPOSITORY = Path(__file__).resolve().parents[4]


class NoSelectionTests(unittest.TestCase):
    """No installation has WhatsApp selected by the launcher any more, whatever an older preparation's receipt says."""

    def test_the_launcher_has_no_whatsapp_selection_and_the_start_does_not_ask_for_one(self):
        for name in ('select_whatsapp', 'shipped_whatsapp'):
            self.assertFalse(hasattr(native_launch, name), name)
        start = Path(native_launch.__file__).read_text()
        for text in ('select_whatsapp', 'shipped_whatsapp', 'initial-extensions'):
            self.assertNotIn(text, start)

    def test_a_new_installation_is_initialized_without_any_selection_even_when_the_receipt_says_whatsapp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        (root / 'runtime').mkdir()
        (root / '.run').mkdir()
        (root / 'runtime/PREPARATION-RECEIPT.json').write_text(json.dumps(
            {'selection': {'whatsapp': True, 'google': True},
             'wheels': [{'key': 'qorqut-whatsapp', 'name': 'qorqut-whatsapp', 'sha256': 'a' * 64}]}))
        instance = root / 'instance'
        record = {'state': 'initialized', 'instance_root': str(instance), 'components': {}}
        commands = []

        def bootstrap(argv, *, env, cwd, log=None):
            commands.append([str(part) for part in argv])
            (instance / 'config').mkdir(parents=True)
            (instance / 'config/initialization-receipt.json').write_text(json.dumps(record))

        with mock.patch.object(native_launch, 'run', side_effect=bootstrap), \
                mock.patch.object(native_launch, 'migrate_treg'), mock.patch.object(native_launch, 'migrate_whatsapp'):
            self.assertEqual(native_launch.initialize(root, {'QORQUT_TIMEZONE': 'UTC'}), record)
        self.assertEqual(len(commands), 1)
        self.assertEqual(commands[0][1:5], ['-I', '-B', '-m', 'qorqut.bootstrap.initialize'])
        self.assertNotIn('--extensions-config', commands[0])
        self.assertFalse((root / '.run/initial-extensions.json').exists())

    def test_an_older_receipt_that_says_whatsapp_adds_no_entry(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        (root / 'runtime').mkdir()
        (root / 'instance/config').mkdir(parents=True)
        (root / 'runtime/PREPARATION-RECEIPT.json').write_text(json.dumps(
            {'selection': {'whatsapp': True, 'openrouter': True, 'google': True, 'slack': True},
             'wheels': [{'key': 'qorqut-whatsapp', 'name': 'qorqut-whatsapp', 'sha256': 'a' * 64}]}))
        config = root / 'instance/config/extensions.json'
        config.write_text(json.dumps({'extensions': [CALENDAR]}))
        # Every selection the launcher still makes leaves the list without a WhatsApp entry.
        for name in ('select_google', 'select_slack', 'select_openrouter'):
            if hasattr(native_launch, name):
                getattr(native_launch, name)(root)
        factories = [item['factory'] for item in json.loads(config.read_text())['extensions']]
        self.assertNotIn(WHATSAPP_FACTORY, factories)

    def test_the_old_factory_stays_known_to_the_update_check_because_the_carry_over_takes_it_out(self):
        self.assertEqual(WHATSAPP_FACTORY, 'qorqut_whatsapp.extension:create')
        self.assertIn(WHATSAPP_FACTORY, native_launch.BUNDLED_FACTORIES)
        update = (Path(native_launch.__file__).parent / 'native_update.py').read_text()
        self.assertIn('launcher.WHATSAPP_FACTORY', update)


class WhatsAppLauncherTests(unittest.TestCase):
    """The launcher keeps the cheap part only: it finds out whether there is anything to carry and, if so, runs the app's
    carry-over with the installation's own Python. ``subprocess.run`` is a fake here: nothing is started."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.instance = self.root / 'instance'
        (self.instance / 'config').mkdir(parents=True)
        (self.instance / 'private').mkdir()
        self.config = self.instance / 'config/extensions.json'
        self.env = {'PATH': '/usr/bin', 'QORQUT_TIMEZONE': 'UTC'}
        self.command = [self.root / 'runtime/venv/bin/python', '-I', '-B', '-m', 'qorqut.bootstrap.whatsapp_carry_over',
                        '--instance-root', self.instance]

    def selection(self, *entries):
        self.config.write_text(json.dumps({'extensions': list(entries)}))

    def migrate(self, **options):
        """(the answer, the fake ``subprocess.run``, what went to standard error)."""
        errors = io.StringIO()
        options.setdefault('return_value', mock.Mock(returncode=0))
        with mock.patch.object(native_launch.subprocess, 'run', **options) as fake, redirect_stderr(errors):
            answer = migrate_whatsapp(self.root, self.env)
        return answer, fake, errors.getvalue()

    def test_nothing_to_carry_starts_nothing(self):
        no_selection = self.migrate()
        self.selection(CALENDAR)
        no_old_entry_and_no_old_file = self.migrate()
        for answer, fake, said in (no_selection, no_old_entry_and_no_old_file):
            self.assertFalse(answer)
            fake.assert_not_called()
            self.assertEqual(said, '')

    def test_an_old_entry_runs_exactly_the_carry_over_with_the_installations_own_python(self):
        self.selection(CALENDAR, {'factory': WHATSAPP_FACTORY, 'config': {}})
        answer, fake, said = self.migrate()
        self.assertTrue(answer)
        fake.assert_called_once_with(self.command, env=self.env, cwd=self.root)
        self.assertEqual(said, '')

    def test_each_old_file_alone_runs_it_too(self):
        self.selection(CALENDAR)
        for name in ('config/whatsapp-personal.json', 'private/whatsapp-personal-send.key', 'private/whatsapp-setup.json',
                     'private/whatsapp'):
            with self.subTest(name=name):
                path = self.instance / name
                if name == 'private/whatsapp':
                    path.mkdir()
                else:
                    path.write_bytes(b'whatever\n')
                answer, fake, said = self.migrate()
                self.assertTrue(answer)
                fake.assert_called_once_with(self.command, env=self.env, cwd=self.root)
                self.assertEqual(said, '')
                if path.is_dir():
                    path.rmdir()
                else:
                    path.unlink()

    def test_a_link_in_the_place_of_an_old_file_counts_as_one(self):
        self.selection(CALENDAR)
        (self.instance / 'private/whatsapp').symlink_to(self.root / 'nowhere')
        answer, fake, said = self.migrate()
        self.assertTrue(answer)
        fake.assert_called_once()

    def test_a_non_zero_exit_says_the_fixed_line_and_the_start_goes_on(self):
        self.selection(CALENDAR, {'factory': WHATSAPP_FACTORY, 'config': {}})
        answer, fake, said = self.migrate(return_value=mock.Mock(returncode=1))
        self.assertTrue(answer)
        fake.assert_called_once()
        self.assertEqual(said, WHATSAPP_CARRY_FAILED + '\n')

    def test_a_program_that_cannot_be_started_says_the_fixed_line_and_the_start_goes_on(self):
        self.selection(CALENDAR, {'factory': WHATSAPP_FACTORY, 'config': {}})
        answer, fake, said = self.migrate(side_effect=FileNotFoundError(2, 'No such file or directory'))
        self.assertTrue(answer)
        fake.assert_called_once()
        self.assertEqual(said, WHATSAPP_CARRY_FAILED + '\n')

    def test_a_selection_that_cannot_be_read_is_said_and_starts_nothing(self):
        for text in ('not json', '[]', '{"extensions": 5}'):
            with self.subTest(text=text):
                self.config.write_text(text)
                answer, fake, said = self.migrate()
                self.assertFalse(answer)
                fake.assert_not_called()
                self.assertEqual(said.strip(), WHATSAPP_CARRY_FAILED)
                self.assertEqual(self.config.read_text(), text)

    def test_the_line_names_no_path(self):
        self.assertNotIn('/', WHATSAPP_CARRY_FAILED)
        self.assertEqual(WHATSAPP_CARRY_FAILED, "WhatsApp's old files could not be fully carried over; what was left in "
                                                "place is tried again at the next start.")

    def fresh_root(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        return Path(temporary.name).resolve()

    def test_an_installation_that_is_already_initialized_is_carried_over_beside_treg(self):
        root = self.fresh_root()
        instance = root / 'instance'
        (instance / 'operations/context-graph').mkdir(parents=True)
        record = {'state': 'initialized', 'instance_root': str(instance), 'components': {}}
        (instance / 'config').mkdir()
        (instance / 'config/initialization-receipt.json').write_text(json.dumps(record))
        with mock.patch.object(native_launch, 'migrate_treg') as treg, \
                mock.patch.object(native_launch, 'migrate_whatsapp') as migrate:
            self.assertEqual(native_launch.initialize(root, self.env), record)
        migrate.assert_called_once_with(root, self.env)
        treg.assert_called_once_with(root, self.env)

    def test_a_new_installation_is_carried_over_beside_treg(self):
        root = self.fresh_root()
        instance = root / 'instance'
        record = {'state': 'initialized', 'instance_root': str(instance), 'components': {}}

        def bootstrap(argv, *, env, cwd, log=None):
            (instance / 'config').mkdir(parents=True)
            (instance / 'config/initialization-receipt.json').write_text(json.dumps(record))

        with mock.patch.object(native_launch, 'run', side_effect=bootstrap), \
                mock.patch.object(native_launch, 'migrate_treg') as treg, \
                mock.patch.object(native_launch, 'migrate_whatsapp') as migrate:
            self.assertEqual(native_launch.initialize(root, self.env), record)
        migrate.assert_called_once_with(root, self.env)
        treg.assert_called_once_with(root, self.env)


class NoWhatsAppWheelTests(unittest.TestCase):
    """The runtime carries the extension's folder: the helper is a file of its package, no wheel is installed for it."""

    def test_the_folder_is_carried_by_the_runtime_source_and_its_files_exist(self):
        import runtime_source
        assets = runtime_source.REQUIRED_RUNTIME_ASSETS['whatsapp']
        self.assertEqual(set(assets), {'qorqut-code/extensions/whatsapp/extension.yaml',
                                       'qorqut-code/extensions/whatsapp/code/qorqut_whatsapp/extension.py',
                                       'qorqut-code/extensions/whatsapp/plugin/skills/whatsapp/SKILL.md',
                                       'qorqut-code/extensions/whatsapp/LICENSE',
                                       'qorqut-code/extensions/whatsapp/LICENSES/GPL-3.0.txt',
                                       'qorqut-code/extensions/whatsapp/SOURCE-AVAILABILITY.md'})
        self.assertEqual([path for path in assets if not (REPOSITORY / path).is_file()], [])
        # Its code/pyproject.toml is no project to build a wheel from, and the Go source and build tools stay out.
        self.assertTrue(runtime_source.extension_folder_project(REPOSITORY, 'qorqut-code/extensions/whatsapp/code/pyproject.toml'))
        for name in ('extensions/whatsapp/native', 'extensions/whatsapp/tools'):
            self.assertIn(name, runtime_source.HOST_EXCLUDES)
        for local in ('extensions/whatsapp/native/main.go', 'extensions/whatsapp/tools/build.py'):
            self.assertEqual(runtime_source.exclusion('qorqut-code', local), 'build-deployment-tools')
        for local in ('extensions/whatsapp/extension.yaml', 'extensions/whatsapp/code/qorqut_whatsapp/extension.py',
                      'extensions/whatsapp/code/qorqut_whatsapp/bin/whatsapp-personal',
                      'extensions/whatsapp/plugin/skills/whatsapp/SKILL.md'):
            self.assertIsNone(runtime_source.exclusion('qorqut-code', local), local)


if __name__ == '__main__':
    unittest.main()
