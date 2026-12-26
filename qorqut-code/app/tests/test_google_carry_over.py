"""An installation made before Google came under the extension contract is carried over by
``qorqut.bootstrap.google_carry_over``, which the launcher and the direct service start run with the installation's own Python:
the old selection entries (the Google connection and the retired Google Calendar extension) leave ``config/extensions.json``,
a Calendar-only installation gets the one marker that makes Google ready for it, and an installation that had Google marks
that its agents holding ``manage_gmail`` are to be switched on. Everything of an earlier set-up (the saved key, a pending
connect, an unused approval) stays where it is, and nothing here prints a secret or stops the start."""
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

from qorqut.bootstrap import google_carry_over
from qorqut.bootstrap.google_carry_over import (CALENDAR_ONLY_FILE, GOOGLE_CALENDAR_FACTORY, GOOGLE_CARRY_FAILED, GOOGLE_FACTORY,
                                                SWITCH_FILE, carry_over, main)
from qorqut_system import private_files

WHATSAPP = {'factory': 'qorqut_whatsapp.extension:create', 'config': {}}
SLACK = {'factory': 'qorqut_slack.extension:create', 'config': {}}
GOOGLE = {'factory': GOOGLE_FACTORY, 'config': {}}
CALENDAR = {'factory': GOOGLE_CALENDAR_FACTORY, 'config': {}}
# Made-up values in the shape of secrets, assembled from words so a secret scanner does not read them as real ones.
SECRET = '-'.join(('made', 'up', 'google', 'client', 'secret', 'for', 'tests'))
REFRESH = '-'.join(('made', 'up', 'google', 'refresh', 'token', 'for', 'tests'))
CLIENT = '-'.join(('made', 'up', 'client', 'id', 'for', 'tests'))
CONNECTION = {'email': 'owner@example.test', 'client_id': CLIENT, 'client_secret': SECRET, 'refresh_token': REFRESH,
              'scopes': ['https://www.googleapis.com/auth/gmail.modify', 'https://www.googleapis.com/auth/calendar'],
              'agent_id': 'agent-1', 'connected_at': '2026-11-29T10:00:00Z'}
OWN_GOOGLE_CALENDAR = {'provider': 'google', 'email': 'owner@example.test', 'client_id': CLIENT, 'client_secret': SECRET,
                       'refresh_token': REFRESH}
FASTMAIL_CALENDAR = {'provider': 'fastmail', 'url': 'https://caldav.example.test/', 'username': 'owner@example.test',
                     'password': '-'.join(('made', 'up', 'password', 'for', 'tests'))}
MARKER = {'format': 1}


class GoogleCarryOverTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.instance = self.root / 'instance'
        (self.instance / 'config').mkdir(parents=True, mode=0o700)
        os.chmod(self.instance, 0o700)
        os.chmod(self.instance / 'config', 0o700)
        self.config = self.instance / 'config/extensions.json'
        self.calendar = self.instance / 'config/calendar.json'
        self.folder = self.instance / 'private/extensions/google'
        self.marker = self.folder / CALENDAR_ONLY_FILE
        self.switch = self.folder / SWITCH_FILE

    def selection(self, *entries):
        self.config.write_text(json.dumps({'extensions': list(entries)}))
        os.chmod(self.config, 0o600)

    def selected(self):
        return json.loads(self.config.read_text())['extensions']

    def calendar_file(self, **connections):
        self.calendar.write_text(json.dumps({'connections': connections}))
        os.chmod(self.calendar, 0o600)

    def private_folder(self):
        self.folder.mkdir(parents=True, mode=0o700)
        for directory in (self.instance / 'private', self.instance / 'private/extensions', self.folder):
            os.chmod(directory, 0o700)

    def saved_key(self):
        self.private_folder()
        (self.folder / 'connection.json').write_text(json.dumps(CONNECTION, sort_keys=True))
        os.chmod(self.folder / 'connection.json', 0o600)

    def assert_private(self, path, mode):
        if os.name == 'nt':
            self.assertTrue(private_files.is_private_and_mine(private_files.stat_folder(path)))
        else:
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), mode)

    def carried(self):
        out, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(errors):
            self.assertTrue(carry_over(self.instance))
        return out.getvalue() + errors.getvalue()

    def assert_no_secret_anywhere(self, said=''):
        for value in (SECRET, REFRESH):
            self.assertNotIn(value, said)
            holders = [path.relative_to(self.instance).as_posix() for path in self.instance.rglob('*')
                       if path.is_file() and value.encode() in path.read_bytes()]
            self.assertTrue(set(holders) <= {'config/calendar.json', 'private/extensions/google/connection.json'}, holders)

    # -- the selection ---------------------------------------------------------------------------------------------------
    def test_the_old_google_entry_leaves_the_selection_and_the_others_stay(self):
        self.selection(WHATSAPP, GOOGLE, SLACK)
        said = self.carried()
        self.assertEqual(self.selected(), [WHATSAPP, SLACK])
        self.assertEqual(said, '')
        self.assertFalse(carry_over(self.instance))            # a second start finds nothing more to do

    def test_the_retired_google_calendar_entry_leaves_too_and_so_do_both_together(self):
        self.selection(CALENDAR, WHATSAPP)
        self.carried()
        self.assertEqual(self.selected(), [WHATSAPP])
        self.selection(CALENDAR, GOOGLE, SLACK)
        self.carried()
        self.assertEqual(self.selected(), [SLACK])

    def test_the_selection_is_written_as_the_launcher_writes_it_and_keeps_its_mode(self):
        self.selection(WHATSAPP, GOOGLE)
        os.chmod(self.config, 0o640)
        self.carried()
        self.assertEqual(self.config.read_text(), json.dumps({'extensions': [WHATSAPP]}, indent=2) + '\n')
        self.assertEqual(stat.S_IMODE(self.config.stat().st_mode), 0o640)

    def test_an_installation_that_never_had_google_is_left_alone(self):
        self.selection(WHATSAPP)
        self.calendar_file(main=OWN_GOOGLE_CALENDAR)
        before = self.config.read_bytes()
        self.assertFalse(carry_over(self.instance))
        self.assertEqual(self.config.read_bytes(), before)
        self.assertFalse((self.instance / 'private').exists())

    def test_a_selection_that_is_missing_or_cannot_be_read_is_not_an_error_that_stops_the_start(self):
        self.assertFalse(carry_over(self.instance))            # no file
        self.config.write_text('not json')
        errors = io.StringIO()
        with redirect_stderr(errors):
            self.assertFalse(carry_over(self.instance))
        self.assertEqual(errors.getvalue().strip(), GOOGLE_CARRY_FAILED)

    def test_a_separately_configured_calendar_account_stays_where_it_is(self):
        self.selection(GOOGLE)
        self.calendar_file(work=FASTMAIL_CALENDAR, main=OWN_GOOGLE_CALENDAR)
        before = self.calendar.read_bytes()
        self.carried()
        self.assertEqual(self.calendar.read_bytes(), before)

    # -- the saved set-up stays ------------------------------------------------------------------------------------------
    def test_a_saved_key_a_pending_connect_and_an_unused_approval_stay_exactly_as_they_are(self):
        self.selection(GOOGLE)
        self.saved_key()
        others = {'pending.json': json.dumps({'state': 'x'}), 'approval.json': json.dumps({'plan': 'y'})}
        for name, content in others.items():
            (self.folder / name).write_text(content)
            os.chmod(self.folder / name, 0o600)
        before = {name: (self.folder / name).read_bytes() for name in ('connection.json', *others)}
        self.carried()
        self.assertEqual({name: (self.folder / name).read_bytes() for name in before}, before)
        self.assertEqual(self.selected(), [])
        self.assert_no_secret_anywhere()

    # -- Calendar only ---------------------------------------------------------------------------------------------------
    def test_a_calendar_only_installation_gets_the_marker_and_nothing_that_gives_it_gmail(self):
        self.selection(CALENDAR)
        self.calendar_file(main=OWN_GOOGLE_CALENDAR, work=FASTMAIL_CALENDAR)
        said = self.carried()
        self.assertEqual(json.loads(self.marker.read_bytes()), MARKER)
        self.assertEqual(self.marker.read_bytes(), json.dumps(MARKER, sort_keys=True).encode())
        self.assert_private(self.marker, 0o600)
        for directory in (self.instance / 'private', self.instance / 'private/extensions', self.folder):
            self.assert_private(directory, 0o700)
        self.assertFalse((self.folder / 'connection.json').exists())
        self.assertEqual(self.selected(), [])
        self.assert_no_secret_anywhere(said)
        # The retired Calendar extension never had Gmail: no agent holds manage_gmail for it, so nothing is to be switched.
        self.assertEqual(sorted(path.name for path in self.folder.iterdir()), [CALENDAR_ONLY_FILE])

    def test_the_marker_is_for_an_own_google_calendar_entry_only(self):
        self.selection(GOOGLE)
        self.calendar_file(work=FASTMAIL_CALENDAR)
        self.carried()
        self.assertFalse(self.marker.exists())
        self.selection(GOOGLE)
        self.calendar.unlink()
        self.carried()
        self.assertFalse(self.marker.exists())

    def test_a_valid_saved_key_needs_no_marker(self):
        self.selection(GOOGLE)
        self.calendar_file(main=OWN_GOOGLE_CALENDAR)
        self.saved_key()
        self.carried()
        self.assertFalse(self.marker.exists())

    def test_a_key_file_that_is_not_valid_is_no_saved_key_so_the_marker_is_written(self):
        self.selection(GOOGLE)
        self.calendar_file(main=OWN_GOOGLE_CALENDAR)
        self.private_folder()
        (self.folder / 'connection.json').write_text('{"email": "owner@example.test"}')
        os.chmod(self.folder / 'connection.json', 0o600)
        self.carried()
        self.assertEqual(json.loads(self.marker.read_bytes()), MARKER)
        self.assertEqual((self.folder / 'connection.json').read_text(), '{"email": "owner@example.test"}')

    def test_a_calendar_file_that_cannot_be_read_counts_as_none_and_does_not_keep_the_entry(self):
        self.selection(GOOGLE)
        self.calendar.write_text('{ not json')
        os.chmod(self.calendar, 0o600)
        self.assertEqual(self.carried(), '')
        self.assertFalse(self.marker.exists())
        self.assertEqual(self.selected(), [])

    @unittest.skipIf(sys.platform == 'win32', 'Windows has no chmod: a file is not widened by its mode here')
    def test_a_calendar_file_that_is_not_private_is_not_read(self):
        self.selection(GOOGLE)
        self.calendar_file(main=OWN_GOOGLE_CALENDAR)
        os.chmod(self.calendar, 0o644)
        self.carried()
        self.assertFalse(self.marker.exists())
        self.assertEqual(self.selected(), [])

    def test_a_marker_that_is_already_there_is_kept_as_it_is(self):
        self.selection(GOOGLE)
        self.calendar_file(main=OWN_GOOGLE_CALENDAR)
        self.private_folder()
        self.marker.write_bytes(json.dumps(MARKER, sort_keys=True).encode())
        os.chmod(self.marker, 0o600)
        stamp = self.marker.stat().st_mtime_ns
        self.carried()
        self.assertEqual(self.marker.stat().st_mtime_ns, stamp)

    # -- the agents holding manage_gmail ------------------------------------------------------------------------------------
    def test_an_installation_that_had_google_marks_that_its_gmail_holders_are_to_be_switched_on(self):
        self.selection(GOOGLE)
        self.carried()
        self.assertEqual(json.loads(self.switch.read_bytes()), MARKER)
        self.assert_private(self.switch, 0o600)

    def test_the_switch_marker_is_written_only_while_an_old_google_entry_is_there(self):
        self.selection(GOOGLE)
        self.carried()
        self.switch.unlink()                                    # what the start does once the switches are made
        self.assertFalse(carry_over(self.instance))             # the entry is gone: nothing to carry, no new marker
        self.assertFalse(self.switch.exists())

    def test_the_retired_calendar_entry_alone_makes_no_switch_marker(self):
        self.selection(CALENDAR)
        self.carried()
        self.assertFalse(self.switch.exists())

    # -- a write that fails is tried again ----------------------------------------------------------------------------------
    def test_a_marker_that_cannot_be_written_keeps_the_entry_and_the_next_start_finishes(self):
        self.selection(GOOGLE, WHATSAPP)
        self.calendar_file(main=OWN_GOOGLE_CALENDAR)
        real = google_carry_over._write_private
        with mock.patch.object(google_carry_over, '_write_private', side_effect=OSError('full')):
            said = self.carried()
        self.assertIn(GOOGLE_CARRY_FAILED, said)
        self.assertEqual(self.selected(), [GOOGLE, WHATSAPP])
        self.assertFalse(self.marker.exists())
        self.assert_no_secret_anywhere(said)
        with mock.patch.object(google_carry_over, '_write_private', side_effect=real):
            self.assertEqual(self.carried(), '')
        self.assertEqual(json.loads(self.marker.read_bytes()), MARKER)
        self.assertEqual(self.selected(), [WHATSAPP])

    def test_a_marker_that_does_not_read_back_keeps_the_entry(self):
        self.selection(GOOGLE)
        self.calendar_file(main=OWN_GOOGLE_CALENDAR)

        def damaged(folder, name, data):
            (folder / name).write_bytes(b'{}')
            os.chmod(folder / name, 0o600)
        with mock.patch.object(google_carry_over, '_write_private', side_effect=damaged):
            said = self.carried()
        self.assertIn(GOOGLE_CARRY_FAILED, said)
        self.assertEqual(self.selected(), [GOOGLE])

    def test_the_selection_that_cannot_be_written_keeps_the_entry_and_the_marker_is_there_for_the_next_start(self):
        self.selection(GOOGLE)
        self.calendar_file(main=OWN_GOOGLE_CALENDAR)
        with mock.patch.object(google_carry_over, '_write_selection', side_effect=OSError('read only')):
            said = self.carried()
        self.assertIn(GOOGLE_CARRY_FAILED, said)
        self.assertEqual(self.selected(), [GOOGLE])
        self.assertEqual(json.loads(self.marker.read_bytes()), MARKER)
        self.assertEqual(self.carried(), '')
        self.assertEqual(self.selected(), [])

    @unittest.skipIf(sys.platform == 'win32', 'Windows has no chmod')
    def test_a_private_folder_that_is_not_private_is_refused_and_the_entry_stays(self):
        self.selection(GOOGLE)
        self.calendar_file(main=OWN_GOOGLE_CALENDAR)
        self.private_folder()
        os.chmod(self.folder, 0o755)
        said = self.carried()
        self.assertIn(GOOGLE_CARRY_FAILED, said)
        self.assertEqual(self.selected(), [GOOGLE])
        self.assertFalse(self.marker.exists())

    # -- the command -----------------------------------------------------------------------------------------------------------
    def test_the_command_exits_zero_whatever_happens_and_says_only_fixed_lines(self):
        self.selection(GOOGLE)
        errors = io.StringIO()
        with redirect_stderr(errors), mock.patch.object(google_carry_over, '_carry_over', side_effect=RuntimeError(SECRET)):
            self.assertEqual(main(['--instance-root', str(self.instance)]), 0)
        self.assertEqual(errors.getvalue().strip(), GOOGLE_CARRY_FAILED)
        self.assertNotIn(SECRET, errors.getvalue())
        self.assertEqual(self.selected(), [GOOGLE])

    def test_the_command_carries_the_installation(self):
        self.selection(GOOGLE, WHATSAPP)
        self.assertEqual(main(['--instance-root', str(self.instance)]), 0)
        self.assertEqual(self.selected(), [WHATSAPP])

    def test_the_old_factory_names_are_the_ones_the_launcher_and_the_updater_know(self):
        self.assertEqual(GOOGLE_FACTORY, 'qorqut_google.extension:create')
        self.assertEqual(GOOGLE_CALENDAR_FACTORY, 'qorqut_google_calendar.extension:create')


if __name__ == '__main__':
    unittest.main()
