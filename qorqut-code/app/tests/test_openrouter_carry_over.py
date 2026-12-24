"""An installation made before OpenRouter came under the extension contract is carried over by
``qorqut.bootstrap.openrouter_carry_over``, which the launcher and the direct service start run with the installation's own
Python: the old key and the voice settings go into OpenRouter's private folder and are read back, then the old entry and
key file leave; whatever cannot be carried stays exactly where it is, and a newer set-up is never replaced."""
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

from qorqut.bootstrap import openrouter_carry_over
from qorqut.bootstrap.openrouter_carry_over import (OPENROUTER_CARRY_FAILED, OPENROUTER_FACTORY, carry_over, main)
from qorqut_system import private_files

CALENDAR = {'factory': 'qorqut_google_calendar.extension:create', 'config': {}}
# Made-up values in the shape of a key. They are assembled from words so a secret scanner does not read them as real ones.
KEY = '-'.join(('made', 'up', 'openrouter', 'key', 'for', 'tests'))
OTHER_KEY = '-'.join(('another', 'made', 'up', 'key', 'for', 'tests'))
MODEL = 'openai/gpt-4o-mini-transcribe'
OTHER_MODEL = 'openai/whisper-1'
KEY_CONFLICT = ("OpenRouter's old key differs from the key it is set up with; the set-up key is kept and the old key "
                "file was left in config/openrouter-key.")
SETTINGS_CONFLICT = ("OpenRouter's old voice settings differ from the settings it has now; the current settings are kept "
                     "and the old ones were saved in OpenRouter's private folder as carried-over.json.")


class OpenRouterCarryOverTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        (self.root / 'runtime').mkdir()
        self.instance = self.root / 'instance'
        (self.instance / 'config').mkdir(parents=True, mode=0o700)
        os.chmod(self.instance, 0o700)
        os.chmod(self.instance / 'config', 0o700)
        self.config = self.instance / 'config/extensions.json'
        self.key_file = self.instance / 'config/openrouter-key'
        self.folder = self.instance / 'private/extensions/openrouter'
        self.setup = self.folder / 'setup.json'
        self.settings = self.folder / 'settings.json'

    def old_installation(self, key=None, settings=None):
        entry = {'factory': OPENROUTER_FACTORY, 'config': {} if settings is None else dict(settings)}
        self.config.write_text(json.dumps({'extensions': [CALENDAR, entry]}))
        if key is not None:
            self.key_file.write_bytes((key + '\n').encode())
            os.chmod(self.key_file, 0o600)

    def selected(self):
        return json.loads(self.config.read_text())['extensions']

    def private_folder(self):
        self.folder.mkdir(parents=True, mode=0o700)
        for directory in (self.instance / 'private', self.instance / 'private/extensions', self.folder):
            os.chmod(directory, 0o700)

    def assert_private(self, path, mode):
        if os.name == "nt":
            # Windows keeps no modes: 0600 and 0700 are the protected access list that names this user alone.
            self.assertTrue(private_files.is_private_and_mine(private_files.stat_folder(path)))
        else:
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), mode)

    def assert_carried(self, key=None, settings=None):
        self.assertTrue(carry_over(self.instance))
        self.assertEqual(self.selected(), [CALENDAR])
        self.assertFalse(self.key_file.exists())
        self.assertEqual(self.setup.exists(), key is not None)
        if key is not None:
            self.assertEqual(json.loads(self.setup.read_bytes()), {'key': key})
            self.assert_private(self.setup, 0o600)
        self.assertEqual(self.settings.exists(), bool(settings))
        if settings:
            self.assertEqual(json.loads(self.settings.read_bytes()), settings)
            self.assert_private(self.settings, 0o600)
        if self.folder.exists():
            for directory in (self.instance / 'private', self.instance / 'private/extensions', self.folder):
                self.assert_private(directory, 0o700)
        # The key is in the set-up's saved value only, never in another file, a log or an error.
        in_files = [path.relative_to(self.instance).as_posix() for path in self.instance.rglob('*')
                    if path.is_file() and KEY.encode() in path.read_bytes()]
        self.assertEqual(in_files, (['private/extensions/openrouter/setup.json'] if key == KEY else []))
        # A second start finds nothing to move and leaves a newer set-up alone.
        self.assertFalse(carry_over(self.instance))
        self.assertEqual(self.selected(), [CALENDAR])

    def carried(self):
        errors = io.StringIO()
        with redirect_stderr(errors):
            self.assertTrue(carry_over(self.instance))
        return errors.getvalue()

    def test_a_kept_key_and_the_voice_settings_an_installation_had_set_are_carried_over(self):
        both = {'transcription_model': MODEL, 'transcription_provider': 'openai'}
        self.old_installation(KEY, both)
        self.assert_carried(KEY, both)

    def test_a_provider_set_to_nothing_is_carried_as_nothing_not_as_the_default(self):
        self.old_installation(KEY, {'transcription_provider': ''})
        self.assert_carried(KEY, {'transcription_provider': ''})

    def test_a_kept_key_without_own_settings_is_carried_over(self):
        self.old_installation(KEY)
        self.assert_carried(KEY)

    def test_settings_without_a_key_are_carried_over(self):
        self.old_installation(settings={'transcription_model': MODEL})
        self.assert_carried(None, {'transcription_model': MODEL})

    def test_an_entry_without_a_key_or_settings_is_removed(self):
        self.old_installation()
        self.assert_carried()
        self.assertFalse(self.folder.exists())

    def test_a_value_the_old_extension_would_not_have_accepted_is_not_carried_and_does_not_keep_the_entry(self):
        self.old_installation(KEY, {'transcription_model': 'whisper', 'transcription_provider': 'Deep Infra'})
        self.assert_carried(KEY)

    def test_the_installation_that_never_had_openrouter_is_left_alone(self):
        self.config.write_text(json.dumps({'extensions': [CALENDAR]}))
        self.assertFalse(carry_over(self.instance))
        self.assertEqual(self.selected(), [CALENDAR])
        self.assertFalse((self.instance / 'private').exists())

    @unittest.skipIf(sys.platform == "win32",
                     "Windows has no chmod: a file's access rules are not widened by its mode; the layer's own Windows "
                     "tests hold a file others may read")
    def test_a_key_file_that_is_not_private_is_neither_carried_nor_removed(self):
        self.old_installation(KEY)
        os.chmod(self.key_file, 0o644)
        line = self.carried()
        self.assertIn(OPENROUTER_CARRY_FAILED, line)
        self.assertTrue(self.key_file.exists())
        self.assertEqual(stat.S_IMODE(self.key_file.stat().st_mode), 0o644)
        self.assertFalse(self.setup.exists())
        self.assertEqual(self.selected(), [CALENDAR])

    @unittest.skipIf(sys.platform == "win32",
                     "Windows has no chmod: a file's access rules are not widened by its mode; the layer's own Windows "
                     "tests hold a file others may read")
    def test_a_private_folder_with_group_access_stops_the_writes_and_leaves_everything_in_place(self):
        settings = {'transcription_model': MODEL}
        self.old_installation(KEY, settings)
        (self.instance / 'private').mkdir(mode=0o700)
        os.chmod(self.instance / 'private', 0o700)
        (self.instance / 'private/extensions').mkdir(mode=0o700)
        os.chmod(self.instance / 'private/extensions', 0o700)
        self.folder.mkdir(mode=0o755)
        os.chmod(self.folder, 0o755)
        line = self.carried()
        self.assertIn(OPENROUTER_CARRY_FAILED, line)
        self.assertTrue(self.key_file.exists())
        self.assertFalse(self.setup.exists())
        self.assertFalse(self.settings.exists())
        self.assertEqual(self.selected(), [CALENDAR, {'factory': OPENROUTER_FACTORY, 'config': settings}])

    def test_a_set_up_file_that_cannot_be_read_leaves_the_old_key_file(self):
        self.old_installation(KEY)
        self.private_folder()
        self.setup.write_bytes(b'not a set-up')
        os.chmod(self.setup, 0o600)
        line = self.carried()
        self.assertIn(OPENROUTER_CARRY_FAILED, line)
        self.assertTrue(self.key_file.exists())
        self.assertEqual(self.setup.read_bytes(), b'not a set-up')
        self.assertEqual(self.selected(), [CALENDAR])

    def test_a_selection_that_cannot_be_read_is_said_and_raises_nothing(self):
        self.config.write_text("not json")
        errors = io.StringIO()
        with redirect_stderr(errors):
            self.assertFalse(carry_over(self.instance))
        self.assertEqual(errors.getvalue().strip(), OPENROUTER_CARRY_FAILED)
        self.assertEqual(self.config.read_text(), "not json")

    def test_every_entry_that_names_openrouter_leaves(self):
        entry = {'factory': OPENROUTER_FACTORY, 'config': {'transcription_model': MODEL}}
        self.config.write_text(json.dumps({'extensions': [CALENDAR, entry, dict(entry)]}))
        self.assertTrue(carry_over(self.instance))
        self.assertEqual(self.selected(), [CALENDAR])
        self.assertEqual(json.loads(self.settings.read_bytes()), {'transcription_model': MODEL})

    def test_entries_with_different_settings_stay_until_they_can_be_reconciled(self):
        first = {'factory': OPENROUTER_FACTORY, 'config': {'transcription_model': MODEL}}
        second = {'factory': OPENROUTER_FACTORY, 'config': {'transcription_model': OTHER_MODEL}}
        self.config.write_text(json.dumps({'extensions': [CALENDAR, first, second]}))
        self.key_file.write_bytes((KEY + '\n').encode())
        os.chmod(self.key_file, 0o600)
        line = self.carried()
        self.assertIn(OPENROUTER_CARRY_FAILED, line)
        self.assertEqual(self.selected(), [CALENDAR, first, second])
        self.assertFalse(self.settings.exists())
        self.assertEqual(json.loads(self.setup.read_bytes()), {'key': KEY})       # the key is carried all the same
        self.assertFalse(self.key_file.exists())

    def test_a_new_set_up_already_in_the_folder_is_not_replaced(self):
        self.old_installation(KEY, {'transcription_model': MODEL})
        self.private_folder()
        for path, data in ((self.setup, b'{"key": "a-newer-key-for-the-test"}'),
                           (self.settings, b'{"transcription_model": "openai/whisper-1"}')):
            path.write_bytes(data)
            os.chmod(path, 0o600)
        self.carried()
        self.assertEqual(self.setup.read_bytes(), b'{"key": "a-newer-key-for-the-test"}')
        self.assertEqual(self.settings.read_bytes(), b'{"transcription_model": "openai/whisper-1"}')
        self.assertTrue(self.key_file.exists())

    def test_the_selection_is_rewritten_as_the_launcher_writes_a_json_file(self):
        self.old_installation(KEY, {'transcription_model': MODEL})
        self.assertTrue(carry_over(self.instance))
        self.assertEqual(self.config.read_bytes(), (json.dumps({'extensions': [CALENDAR]}, indent=2) + '\n').encode())

    @unittest.skipIf(sys.platform == "win32", "Windows has no chmod: a file's mode is not set or read there")
    def test_the_selection_keeps_the_mode_it_had(self):
        for mode in (0o600, 0o640):
            with self.subTest(mode=oct(mode)):
                self.old_installation(KEY)
                os.chmod(self.config, mode)
                self.assertTrue(carry_over(self.instance))
                self.assertEqual(stat.S_IMODE(self.config.stat().st_mode), mode)

    def test_main_carries_the_installation_over_says_nothing_and_exits_zero(self):
        self.old_installation(KEY, {'transcription_model': MODEL})
        errors = io.StringIO()
        with redirect_stderr(errors):
            self.assertEqual(main(['--instance-root', str(self.instance)]), 0)
        self.assertEqual(errors.getvalue(), '')
        self.assertEqual(self.selected(), [CALENDAR])
        self.assertEqual(json.loads(self.setup.read_bytes()), {'key': KEY})
        self.assertFalse(self.key_file.exists())

    def test_main_exits_zero_and_says_the_fixed_line_when_something_unexpected_goes_wrong(self):
        errors = io.StringIO()
        with mock.patch.object(openrouter_carry_over, 'carry_over', side_effect=RuntimeError(KEY)), redirect_stderr(errors):
            self.assertEqual(main(['--instance-root', str(self.instance)]), 0)
        self.assertEqual(errors.getvalue().strip(), OPENROUTER_CARRY_FAILED)
        self.assertNotIn(KEY, errors.getvalue())

    def test_carry_over_itself_never_raises(self):
        self.old_installation(KEY)
        errors = io.StringIO()
        with mock.patch.object(openrouter_carry_over, '_old_key', side_effect=RuntimeError(KEY)), redirect_stderr(errors):
            carry_over(self.instance)
        self.assertIn(OPENROUTER_CARRY_FAILED, errors.getvalue())
        self.assertNotIn(KEY, errors.getvalue())
        self.assertTrue(self.key_file.exists())

    # -- a failure after each write: the next start finishes with the same key and the same model ----------------------
    def finishes_on_retry(self):
        retried = carry_over(self.instance)
        third_start = carry_over(self.instance)
        self.assertTrue(retried)
        self.assertFalse(third_start)
        self.assertEqual(json.loads(self.setup.read_bytes()), {'key': KEY})
        self.assertEqual(json.loads(self.settings.read_bytes()), {'transcription_model': MODEL})
        self.assertEqual(self.selected(), [CALENDAR])
        self.assertFalse(self.key_file.exists())

    def test_a_failure_writing_the_key_still_writes_the_settings_and_retries_the_key(self):
        self.old_installation(KEY, {'transcription_model': MODEL})
        write_private = openrouter_carry_over._write_private

        def fail_setup(folder, name, data):
            if name == 'setup.json':
                raise OSError('setup write failed')
            return write_private(folder, name, data)

        with mock.patch.object(openrouter_carry_over, '_write_private', side_effect=fail_setup):
            line = self.carried()
        self.assertIn(OPENROUTER_CARRY_FAILED, line)
        self.assertEqual(json.loads(self.settings.read_bytes()), {'transcription_model': MODEL})
        self.assertEqual(self.key_file.read_text().strip(), KEY)                 # the old key is still where it was
        self.finishes_on_retry()

    def test_a_failure_writing_the_settings_keeps_the_entry_and_retries_them(self):
        self.old_installation(KEY, {'transcription_model': MODEL})
        write_private = openrouter_carry_over._write_private

        def fail_settings(folder, name, data):
            if name == 'settings.json':
                raise OSError('settings write failed')
            return write_private(folder, name, data)

        with mock.patch.object(openrouter_carry_over, '_write_private', side_effect=fail_settings):
            line = self.carried()
        after_failure = self.selected()
        key_safe = self.key_file.exists() or (self.setup.exists() and json.loads(self.setup.read_bytes()) == {'key': KEY})
        self.assertIn(OPENROUTER_CARRY_FAILED, line)
        self.assertEqual(len(after_failure), 2)
        self.assertEqual(after_failure[1]['config'], {'transcription_model': MODEL})
        self.assertTrue(key_safe)
        self.finishes_on_retry()

    def test_a_failure_rewriting_the_selection_retries_after_both_values_are_staged(self):
        self.old_installation(KEY, {'transcription_model': MODEL})
        atomic_write = openrouter_carry_over.atomic_write

        def fail_selection(path, data, **kwargs):
            if path == self.config:
                raise OSError('selection write failed')
            return atomic_write(path, data, **kwargs)

        with mock.patch.object(openrouter_carry_over, 'atomic_write', side_effect=fail_selection):
            line = self.carried()
        self.assertEqual(self.selected()[1]['config'], {'transcription_model': MODEL})
        self.assertEqual(json.loads(self.setup.read_bytes()), {'key': KEY})
        self.assertEqual(json.loads(self.settings.read_bytes()), {'transcription_model': MODEL})
        self.assertIn(OPENROUTER_CARRY_FAILED, line)
        self.finishes_on_retry()

    def test_a_failure_removing_the_old_key_file_retries_once_the_entry_is_gone(self):
        self.old_installation(KEY, {'transcription_model': MODEL})
        with mock.patch.object(openrouter_carry_over.private_files, 'remove_entry', side_effect=OSError('remove failed')):
            line = self.carried()
        self.assertIn(OPENROUTER_CARRY_FAILED, line)
        self.assertEqual(self.selected(), [CALENDAR])                            # the entry went after both were read back
        self.assertEqual(self.key_file.read_text().strip(), KEY)
        self.assertEqual(json.loads(self.setup.read_bytes()), {'key': KEY})
        # The next start has an old key file and no old entry: it is still carried, and the settings stay as they were.
        self.assertTrue(carry_over(self.instance))
        self.assertFalse(carry_over(self.instance))
        self.assertFalse(self.key_file.exists())
        self.assertEqual(json.loads(self.setup.read_bytes()), {'key': KEY})
        self.assertEqual(json.loads(self.settings.read_bytes()), {'transcription_model': MODEL})

    # -- what is read back before anything old is removed -------------------------------------------------------------
    def test_the_entry_and_the_key_file_stay_when_what_was_written_does_not_read_back(self):
        self.old_installation(KEY, {'transcription_model': MODEL})
        with mock.patch.object(openrouter_carry_over, '_kept_key', return_value=None), \
                mock.patch.object(openrouter_carry_over, '_kept_settings', return_value=None):
            line = self.carried()
        self.assertIn(OPENROUTER_CARRY_FAILED, line)
        self.assertTrue(self.key_file.exists())
        self.assertEqual(self.selected()[1]['config'], {'transcription_model': MODEL})

    def test_unconfigured_installation_writes_and_says_nothing(self):
        selection = json.dumps({'extensions': [CALENDAR]}).encode()
        self.config.write_bytes(selection)
        output, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            self.assertFalse(carry_over(self.instance))
        self.assertEqual(self.config.read_bytes(), selection)
        self.assertFalse((self.instance / 'private').exists())
        self.assertEqual(output.getvalue(), '')
        self.assertEqual(errors.getvalue(), '')

    def test_an_old_entry_without_settings_does_not_create_a_settings_file(self):
        self.old_installation(KEY)
        self.assertTrue(carry_over(self.instance))
        self.assertFalse(self.settings.exists())
        self.assertEqual(json.loads(self.setup.read_bytes()), {'key': KEY})
        self.assertFalse(self.key_file.exists())

    def test_matching_destinations_are_left_unchanged_and_sources_retired(self):
        self.old_installation(KEY, {'transcription_model': MODEL})
        self.private_folder()
        setup = json.dumps({'key': KEY}, indent=2).encode()
        settings = b'{ "transcription_model": "openai/gpt-4o-mini-transcribe" }\n'
        for path, data in ((self.setup, setup), (self.settings, settings)):
            path.write_bytes(data)
            os.chmod(path, 0o600)
        output, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            self.assertTrue(carry_over(self.instance))
        self.assertEqual(self.setup.read_bytes(), setup)
        self.assertEqual(self.settings.read_bytes(), settings)
        self.assertEqual(self.selected(), [CALENDAR])
        self.assertFalse(self.key_file.exists())
        self.assertEqual(output.getvalue(), '')
        self.assertEqual(errors.getvalue(), '')

    def test_a_different_destination_key_is_kept_and_neither_key_is_printed(self):
        self.old_installation(KEY)
        self.private_folder()
        setup = json.dumps({'key': OTHER_KEY}).encode()
        self.setup.write_bytes(setup)
        os.chmod(self.setup, 0o600)
        output, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            self.assertTrue(carry_over(self.instance))
        lines = output.getvalue() + errors.getvalue()
        self.assertEqual(self.setup.read_bytes(), setup)
        self.assertEqual(self.key_file.read_text().strip(), KEY)
        self.assertEqual(self.selected(), [CALENDAR])
        self.assertIn(KEY_CONFLICT, lines)
        self.assertNotIn(OPENROUTER_CARRY_FAILED, lines)
        self.assertNotIn(KEY, lines)
        self.assertNotIn(OTHER_KEY, lines)

    def test_a_key_conflict_and_a_real_failure_together_say_both_lines(self):
        self.old_installation(KEY, {'transcription_model': MODEL})
        self.private_folder()
        setup = json.dumps({'key': OTHER_KEY}).encode()
        self.setup.write_bytes(setup)
        self.settings.write_bytes(b'not json')
        for path in (self.setup, self.settings):
            os.chmod(path, 0o600)
        output, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            self.assertTrue(carry_over(self.instance))
        lines = output.getvalue() + errors.getvalue()
        self.assertEqual(self.setup.read_bytes(), setup)
        self.assertEqual(self.settings.read_bytes(), b'not json')
        self.assertEqual(self.key_file.read_text().strip(), KEY)
        self.assertEqual(self.selected()[1]['config'], {'transcription_model': MODEL})
        self.assertIn(KEY_CONFLICT, lines)
        self.assertIn(OPENROUTER_CARRY_FAILED, lines)
        self.assertNotIn(KEY, lines)
        self.assertNotIn(OTHER_KEY, lines)

    def test_different_destination_settings_are_kept_and_the_old_ones_saved_once(self):
        self.old_installation(settings={'transcription_model': MODEL})
        self.private_folder()
        settings = b'{ "transcription_model": "openai/whisper-1" }\n'
        self.settings.write_bytes(settings)
        os.chmod(self.settings, 0o600)
        output, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            self.assertTrue(carry_over(self.instance))
        saved = self.folder / 'carried-over.json'
        self.assertEqual(self.settings.read_bytes(), settings)
        self.assertEqual(json.loads(saved.read_bytes()), {'transcription_model': MODEL})
        self.assert_private(saved, 0o600)
        self.assertEqual(self.selected(), [CALENDAR])
        self.assertIn(SETTINGS_CONFLICT, output.getvalue() + errors.getvalue())
        with mock.patch.object(openrouter_carry_over, '_write_private', wraps=openrouter_carry_over._write_private) as write:
            self.assertFalse(carry_over(self.instance))
        write.assert_not_called()
        self.assertEqual(json.loads(saved.read_bytes()), {'transcription_model': MODEL})

    def test_destination_settings_that_cannot_be_read_leave_the_entry_and_the_file(self):
        self.old_installation(settings={'transcription_model': MODEL})
        self.private_folder()
        self.settings.write_bytes(b'not json')
        os.chmod(self.settings, 0o600)
        line = self.carried()
        self.assertEqual(self.settings.read_bytes(), b'not json')
        self.assertEqual(self.selected()[1]['config'], {'transcription_model': MODEL})
        self.assertIn(OPENROUTER_CARRY_FAILED, line)

    def test_unreadable_settings_do_not_hold_back_a_matching_key(self):
        self.old_installation(KEY, {'transcription_model': MODEL})
        self.private_folder()
        self.setup.write_bytes(json.dumps({'key': KEY}).encode())
        self.settings.write_bytes(b'not json')
        for path in (self.setup, self.settings):
            os.chmod(path, 0o600)
        line = self.carried()
        self.assertFalse(self.key_file.exists())
        self.assertEqual(self.settings.read_bytes(), b'not json')
        self.assertEqual(self.selected()[1]['config'], {'transcription_model': MODEL})
        self.assertIn(OPENROUTER_CARRY_FAILED, line)


if __name__ == '__main__':
    unittest.main()
