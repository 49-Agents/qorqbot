"""An installation made before Slack came under the extension contract is carried over by
``qorqut.bootstrap.slack_carry_over``, which the launcher and the direct service start run with the installation's own
Python: the old connection record (``private/slack/connection.json``, eight keys, two of them tokens) is split into Slack's
private folder (``setup.json`` with the two tokens, ``connection.json`` with the rest) and read back, and only then do the
old record and the old selection entry leave. Whatever cannot be carried stays exactly where it is, a newer set-up is never
replaced, nothing here prints a token, and nothing raises."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import unittest
from unittest import mock

from qorqut.bootstrap import slack_carry_over
from qorqut.bootstrap.slack_carry_over import SLACK_CARRY_CONFLICT, SLACK_CARRY_FAILED, SLACK_FACTORY, carry_over, main
from qorqut_system import private_files

CALENDAR = {'factory': 'qorqut_google_calendar.extension:create', 'config': {}}
# Made-up values in the shape of a token. They are assembled from words so a secret scanner does not read them as real ones.
APP_TOKEN = '-'.join(('xapp', '1', 'made', 'up', 'app', 'token', 'for', 'tests'))
USER_TOKEN = '-'.join(('xoxp', 'made', 'up', 'user', 'token', 'for', 'tests'))
OTHER_APP = '-'.join(('xapp', '1', 'another', 'made', 'up', 'app', 'token'))
OTHER_USER = '-'.join(('xoxp', 'another', 'made', 'up', 'user', 'token'))
RECORD = {'team_id': 'T1', 'team_name': 'Acme', 'user_id': 'U1', 'user_name': 'owner', 'agent_id': 'agent-1',
          'app_token': APP_TOKEN, 'user_token': USER_TOKEN, 'connected_at': '2026-11-29T10:00:00Z'}
TOKENS = {'app_token': APP_TOKEN, 'user_token': USER_TOKEN}
IDENTITY = {key: value for key, value in RECORD.items() if key not in TOKENS}


class SlackCarryOverTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.instance = self.root / 'instance'
        (self.instance / 'config').mkdir(parents=True, mode=0o700)
        os.chmod(self.instance, 0o700)
        os.chmod(self.instance / 'config', 0o700)
        self.config = self.instance / 'config/extensions.json'
        self.old_folder = self.instance / 'private/slack'
        self.old = self.old_folder / 'connection.json'
        self.folder = self.instance / 'private/extensions/slack'
        self.setup = self.folder / 'setup.json'
        self.connection = self.folder / 'connection.json'

    # -- fixtures ------------------------------------------------------------------------------------------------------
    def old_installation(self, record=RECORD, *, entry=True):
        entries = [CALENDAR, {'factory': SLACK_FACTORY, 'config': {}}] if entry else [CALENDAR]
        self.config.write_text(json.dumps({'extensions': entries}))
        if record is not None:
            self.old_folder.mkdir(parents=True, mode=0o700)
            os.chmod(self.instance / 'private', 0o700)
            os.chmod(self.old_folder, 0o700)
            self.old.write_bytes(json.dumps(record, sort_keys=True).encode())
            os.chmod(self.old, 0o600)

    def selected(self):
        return json.loads(self.config.read_text())['extensions']

    def private_folder(self):
        self.folder.mkdir(parents=True, mode=0o700)
        for directory in (self.instance / 'private', self.instance / 'private/extensions', self.folder):
            os.chmod(directory, 0o700)

    def write_private(self, path, data):
        path.write_bytes(data)
        os.chmod(path, 0o600)

    def assert_private(self, path, mode):
        if os.name == 'nt':
            self.assertTrue(private_files.is_private_and_mine(private_files.stat_folder(path)))
        else:
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), mode)

    def carried(self):
        errors = io.StringIO()
        with redirect_stderr(errors):
            self.assertTrue(carry_over(self.instance))
        return errors.getvalue()

    def assert_carried(self, record=RECORD):
        self.assertTrue(carry_over(self.instance))
        self.assertEqual(self.selected(), [CALENDAR])
        self.assertEqual(json.loads(self.setup.read_bytes()), {key: record[key] for key in TOKENS})
        self.assertEqual(json.loads(self.connection.read_bytes()), {key: record[key] for key in IDENTITY})
        for path in (self.setup, self.connection):
            self.assert_private(path, 0o600)
        for directory in (self.instance / 'private', self.instance / 'private/extensions', self.folder):
            self.assert_private(directory, 0o700)
        self.assertFalse(self.old.exists())
        self.assertFalse(self.old_folder.exists())
        # The tokens are in the set-up's saved values only, never in the identity file or anywhere else.
        holders = [path.relative_to(self.instance).as_posix() for path in self.instance.rglob('*')
                   if path.is_file() and (record['app_token'].encode() in path.read_bytes()
                                          or record['user_token'].encode() in path.read_bytes())]
        self.assertEqual(holders, ['private/extensions/slack/setup.json'])
        # A second start finds nothing to move and leaves the carried files alone.
        self.assertFalse(carry_over(self.instance))
        self.assertEqual(self.selected(), [CALENDAR])

    # -- what is carried -----------------------------------------------------------------------------------------------
    def test_the_record_is_split_into_the_tokens_and_the_rest_and_the_old_record_and_entry_leave(self):
        self.old_installation()
        self.assert_carried()

    def test_an_entry_with_no_record_is_removed_and_nothing_is_made(self):
        self.old_installation(None)
        self.assertTrue(carry_over(self.instance))
        self.assertEqual(self.selected(), [CALENDAR])
        self.assertFalse((self.instance / 'private').exists())

    def test_a_record_without_an_entry_is_still_carried(self):
        self.old_installation(entry=False)
        self.assert_carried()

    def test_every_entry_that_names_slack_leaves(self):
        self.old_installation()
        entry = {'factory': SLACK_FACTORY, 'config': {}}
        self.config.write_text(json.dumps({'extensions': [CALENDAR, entry, dict(entry)]}))
        self.assertTrue(carry_over(self.instance))
        self.assertEqual(self.selected(), [CALENDAR])

    def test_the_installation_that_never_had_slack_is_left_alone(self):
        self.config.write_text(json.dumps({'extensions': [CALENDAR]}))
        output, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            self.assertFalse(carry_over(self.instance))
        self.assertEqual(self.selected(), [CALENDAR])
        self.assertFalse((self.instance / 'private').exists())
        self.assertEqual((output.getvalue(), errors.getvalue()), ('', ''))

    def test_the_selection_is_rewritten_as_the_launcher_writes_a_json_file(self):
        self.old_installation()
        self.assertTrue(carry_over(self.instance))
        self.assertEqual(self.config.read_bytes(), (json.dumps({'extensions': [CALENDAR]}, indent=2) + '\n').encode())

    @unittest.skipIf(sys.platform == 'win32', "Windows has no chmod: a file's mode is not set or read there")
    def test_the_selection_keeps_the_mode_it_had(self):
        for mode in (0o600, 0o640):
            with self.subTest(mode=oct(mode)):
                self.old_installation()
                os.chmod(self.config, mode)
                self.assertTrue(carry_over(self.instance))
                self.assertEqual(stat.S_IMODE(self.config.stat().st_mode), mode)
                shutil_rmtree(self.instance / 'private')

    # -- what is left in place -----------------------------------------------------------------------------------------
    @unittest.skipIf(sys.platform == 'win32',
                     "Windows has no chmod: a file's access rules are not widened by its mode")
    def test_a_record_that_is_not_private_is_neither_carried_nor_removed(self):
        self.old_installation()
        os.chmod(self.old, 0o644)
        line = self.carried()
        self.assertIn(SLACK_CARRY_FAILED, line)
        self.assertTrue(self.old.exists())
        self.assertFalse(self.setup.exists())
        self.assertFalse(self.connection.exists())
        self.assertNotIn(APP_TOKEN + USER_TOKEN, line)

    def test_a_record_that_is_not_the_eight_keys_is_neither_carried_nor_removed(self):
        for record in ({**RECORD, 'extra': 'x'}, {key: value for key, value in RECORD.items() if key != 'agent_id'},
                       {**RECORD, 'user_token': ''}, {**RECORD, 'team_id': 7}):
            with self.subTest(keys=sorted(record)):
                self.old_installation(record)
                line = self.carried()
                self.assertIn(SLACK_CARRY_FAILED, line)
                self.assertTrue(self.old.exists())
                self.assertFalse(self.folder.exists())
                shutil_rmtree(self.instance / 'private')
        self.old_installation(None)
        self.old_folder.mkdir(parents=True, mode=0o700)
        for directory in (self.instance / 'private', self.old_folder):
            os.chmod(directory, 0o700)
        self.write_private(self.old, b'not json ' + USER_TOKEN.encode())
        line = self.carried()
        self.assertIn(SLACK_CARRY_FAILED, line)
        self.assertNotIn(USER_TOKEN, line)
        self.assertEqual(self.old.read_bytes(), b'not json ' + USER_TOKEN.encode())

    @unittest.skipIf(sys.platform == 'win32',
                     "Windows has no chmod: a file's access rules are not widened by its mode")
    def test_a_private_folder_with_group_access_stops_the_writes_and_leaves_everything_in_place(self):
        self.old_installation()
        self.private_folder()
        os.chmod(self.folder, 0o755)
        line = self.carried()
        self.assertIn(SLACK_CARRY_FAILED, line)
        self.assertTrue(self.old.exists())
        self.assertFalse(self.setup.exists())
        self.assertFalse(self.connection.exists())
        self.assertEqual(self.selected(), [CALENDAR])

    def test_a_selection_that_cannot_be_read_is_said_and_raises_nothing(self):
        self.config.write_text('not json')
        errors = io.StringIO()
        with redirect_stderr(errors):
            self.assertFalse(carry_over(self.instance))
        self.assertEqual(errors.getvalue().strip(), SLACK_CARRY_FAILED)
        self.assertEqual(self.config.read_text(), 'not json')

    def test_a_newer_set_up_already_in_the_folder_is_not_replaced_and_the_conflict_is_said_without_a_token(self):
        self.old_installation()
        self.private_folder()
        newer_tokens = json.dumps({'app_token': OTHER_APP, 'user_token': OTHER_USER}).encode()
        newer_identity = json.dumps({**IDENTITY, 'team_id': 'T2'}).encode()
        self.write_private(self.setup, newer_tokens)
        self.write_private(self.connection, newer_identity)
        output, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            self.assertTrue(carry_over(self.instance))
        lines = output.getvalue() + errors.getvalue()
        self.assertEqual((self.setup.read_bytes(), self.connection.read_bytes()), (newer_tokens, newer_identity))
        self.assertTrue(self.old.exists())                       # kept on purpose, so nothing is retried
        self.assertEqual(self.selected(), [CALENDAR])
        self.assertIn(SLACK_CARRY_CONFLICT, lines)
        self.assertNotIn(SLACK_CARRY_FAILED, lines)
        for token in (APP_TOKEN, USER_TOKEN, OTHER_APP, OTHER_USER):
            self.assertNotIn(token, lines)

    def test_matching_destinations_are_left_unchanged_and_the_old_record_retired(self):
        self.old_installation()
        self.private_folder()
        tokens = json.dumps(TOKENS, indent=2).encode()
        identity = json.dumps(IDENTITY, indent=2).encode()
        self.write_private(self.setup, tokens)
        self.write_private(self.connection, identity)
        output, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            self.assertTrue(carry_over(self.instance))
        self.assertEqual((self.setup.read_bytes(), self.connection.read_bytes()), (tokens, identity))
        self.assertFalse(self.old.exists())
        self.assertEqual(self.selected(), [CALENDAR])
        self.assertEqual((output.getvalue(), errors.getvalue()), ('', ''))

    def test_a_destination_that_cannot_be_read_leaves_the_old_record(self):
        self.old_installation()
        self.private_folder()
        self.write_private(self.setup, b'not a set-up')
        line = self.carried()
        self.assertIn(SLACK_CARRY_FAILED, line)
        self.assertTrue(self.old.exists())
        self.assertEqual(self.setup.read_bytes(), b'not a set-up')
        self.assertFalse(self.connection.exists())

    # -- main and the guarantees --------------------------------------------------------------------------------------
    def test_main_carries_the_installation_over_says_nothing_and_exits_zero(self):
        self.old_installation()
        errors = io.StringIO()
        with redirect_stderr(errors):
            self.assertEqual(main(['--instance-root', str(self.instance)]), 0)
        self.assertEqual(errors.getvalue(), '')
        self.assertEqual(self.selected(), [CALENDAR])
        self.assertEqual(json.loads(self.setup.read_bytes()), TOKENS)
        self.assertFalse(self.old.exists())

    def test_main_exits_zero_and_says_the_fixed_line_when_something_unexpected_goes_wrong(self):
        errors = io.StringIO()
        with mock.patch.object(slack_carry_over, 'carry_over', side_effect=RuntimeError(USER_TOKEN)), redirect_stderr(errors):
            self.assertEqual(main(['--instance-root', str(self.instance)]), 0)
        self.assertEqual(errors.getvalue().strip(), SLACK_CARRY_FAILED)
        self.assertNotIn(USER_TOKEN, errors.getvalue())

    def test_carry_over_itself_never_raises(self):
        self.old_installation()
        errors = io.StringIO()
        with mock.patch.object(slack_carry_over, '_old_record', side_effect=RuntimeError(USER_TOKEN)), redirect_stderr(errors):
            carry_over(self.instance)
        self.assertIn(SLACK_CARRY_FAILED, errors.getvalue())
        self.assertNotIn(USER_TOKEN, errors.getvalue())
        self.assertTrue(self.old.exists())

    # -- a failure after each step: the next start finishes with the same tokens and the same identity ------------------
    def finishes_on_retry(self):
        retried = carry_over(self.instance)
        third_start = carry_over(self.instance)
        self.assertTrue(retried)
        self.assertFalse(third_start)
        self.assertEqual(json.loads(self.setup.read_bytes()), TOKENS)
        self.assertEqual(json.loads(self.connection.read_bytes()), IDENTITY)
        self.assertEqual(self.selected(), [CALENDAR])
        self.assertFalse(self.old.exists())
        self.assertFalse(self.old_folder.exists())

    def fail_on(self, name):
        write_private = slack_carry_over._write_private

        def failing(folder, written, data):
            if written == name:
                raise OSError(name + ' write failed')
            return write_private(folder, written, data)
        return mock.patch.object(slack_carry_over, '_write_private', side_effect=failing)

    def test_a_failure_writing_the_tokens_leaves_the_old_record_and_retries(self):
        self.old_installation()
        with self.fail_on('setup.json'):
            line = self.carried()
        self.assertIn(SLACK_CARRY_FAILED, line)
        self.assertTrue(self.old.exists())
        self.assertFalse(self.setup.exists())
        self.finishes_on_retry()

    def test_a_failure_writing_the_identity_after_the_tokens_leaves_the_old_record_and_retries(self):
        self.old_installation()
        with self.fail_on('connection.json'):
            line = self.carried()
        self.assertIn(SLACK_CARRY_FAILED, line)
        self.assertTrue(self.old.exists())
        self.assertEqual(json.loads(self.setup.read_bytes()), TOKENS)
        self.assertFalse(self.connection.exists())
        self.finishes_on_retry()

    def test_a_failure_rewriting_the_selection_retries_after_both_files_are_staged(self):
        self.old_installation()
        atomic_write = slack_carry_over.atomic_write

        def fail_selection(path, data, **kwargs):
            if path == self.config:
                raise OSError('selection write failed')
            return atomic_write(path, data, **kwargs)
        with mock.patch.object(slack_carry_over, 'atomic_write', side_effect=fail_selection):
            line = self.carried()
        self.assertIn(SLACK_CARRY_FAILED, line)
        self.assertEqual(len(self.selected()), 2)
        self.assertEqual(json.loads(self.setup.read_bytes()), TOKENS)
        self.assertEqual(json.loads(self.connection.read_bytes()), IDENTITY)
        self.finishes_on_retry()

    def test_a_failure_removing_the_old_record_retries_once_the_entry_is_gone(self):
        self.old_installation()
        with mock.patch.object(slack_carry_over.private_files, 'remove_entry', side_effect=OSError('remove failed')):
            line = self.carried()
        self.assertIn(SLACK_CARRY_FAILED, line)
        self.assertEqual(self.selected(), [CALENDAR])              # the entry went after both files were read back
        self.assertTrue(self.old.exists())
        # The next start has an old record and no old entry: it is still carried and nothing is written again.
        with mock.patch.object(slack_carry_over, '_write_private', wraps=slack_carry_over._write_private) as write:
            self.assertTrue(carry_over(self.instance))
        write.assert_not_called()
        self.assertFalse(carry_over(self.instance))
        self.assertFalse(self.old.exists())
        self.assertEqual(json.loads(self.setup.read_bytes()), TOKENS)

    def test_the_old_record_stays_when_what_was_written_does_not_read_back(self):
        self.old_installation()
        with mock.patch.object(slack_carry_over, '_kept_tokens', return_value=None):
            line = self.carried()
        self.assertIn(SLACK_CARRY_FAILED, line)
        self.assertTrue(self.old.exists())


def shutil_rmtree(path):
    import shutil
    shutil.rmtree(path, ignore_errors=True)


if __name__ == '__main__':
    unittest.main()
