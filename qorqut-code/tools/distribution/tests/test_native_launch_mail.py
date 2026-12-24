"""The email engine came under the extension contract: an installation made before is handed to the app's carry-over by its
launcher (the work itself is tested with the app: ``app/tests/test_mail_carry_over.py``). The launcher keeps the cheap part: it
finds out whether the engine's old private folder is still there and, if so, runs the app's carry-over with the installation's
own Python.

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
from native_launch import MAIL_CARRY_FAILED, migrate_mail  # noqa: E402


class MailLauncherTests(unittest.TestCase):
    """``subprocess.run`` is a fake here: nothing is started."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.instance = self.root / 'instance'
        self.old = self.instance / 'private/mail-engine'
        self.env = {'PATH': '/usr/bin', 'QORQUT_TIMEZONE': 'UTC'}
        self.command = [self.root / 'runtime/venv/bin/python', '-I', '-B', '-m', 'qorqut.bootstrap.mail_carry_over',
                        '--instance-root', self.instance]

    def migrate(self, **options):
        """(the answer, the fake ``subprocess.run``, what went to standard error)."""
        errors = io.StringIO()
        options.setdefault('return_value', mock.Mock(returncode=0))
        with mock.patch.object(native_launch.subprocess, 'run', **options) as fake, redirect_stderr(errors):
            answer = migrate_mail(self.root, self.env)
        return answer, fake, errors.getvalue()

    def test_nothing_to_carry_starts_nothing(self):
        no_instance = self.migrate()
        (self.instance / 'private').mkdir(parents=True)
        no_old_folder = self.migrate()
        for answer, fake, said in (no_instance, no_old_folder):
            self.assertFalse(answer)
            fake.assert_not_called()
            self.assertEqual(said, '')

    def test_an_old_folder_runs_exactly_the_carry_over_with_the_installations_own_python(self):
        self.old.mkdir(parents=True)
        answer, fake, said = self.migrate()
        self.assertTrue(answer)
        fake.assert_called_once_with(self.command, env=self.env, cwd=self.root)
        self.assertEqual(said, '')

    def test_it_needs_no_selection_file(self):
        self.old.mkdir(parents=True)
        self.assertFalse((self.instance / 'config/extensions.json').exists())
        answer, fake, said = self.migrate()
        self.assertTrue(answer)
        fake.assert_called_once()

    def test_a_non_zero_exit_says_the_fixed_line_and_the_start_goes_on(self):
        self.old.mkdir(parents=True)
        answer, fake, said = self.migrate(return_value=mock.Mock(returncode=1))
        self.assertTrue(answer)
        fake.assert_called_once()
        self.assertEqual(said, MAIL_CARRY_FAILED + '\n')

    def test_a_program_that_cannot_be_started_says_the_fixed_line_and_the_start_goes_on(self):
        self.old.mkdir(parents=True)
        answer, fake, said = self.migrate(side_effect=FileNotFoundError(2, 'No such file or directory'))
        self.assertTrue(answer)
        fake.assert_called_once()
        self.assertEqual(said, MAIL_CARRY_FAILED + '\n')

    def test_the_line_names_no_path(self):
        self.assertNotIn('/', MAIL_CARRY_FAILED)
        self.assertIn('email engine', MAIL_CARRY_FAILED)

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
        with mock.patch.object(native_launch, 'migrate_treg') as treg, mock.patch.object(native_launch, 'migrate_mail') as migrate:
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
                mock.patch.object(native_launch, 'migrate_mail') as migrate:
            self.assertEqual(native_launch.initialize(root, self.env), record)
        migrate.assert_called_once_with(root, self.env)
        treg.assert_called_once_with(root, self.env)


if __name__ == '__main__':
    unittest.main()
