"""An installation made before treg came under the extension contract is carried over by
``qorqut.bootstrap.treg_carry_over``, which the launcher runs with the installation's own Python: the old key and
ceiling go into treg's private folder, the old entry and key file leave, and whatever cannot be carried stays exactly
where it is."""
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

from qorqut.bootstrap import treg_carry_over
from qorqut.bootstrap.treg_carry_over import TREG_CARRY_FAILED, TREG_FACTORY, carry_over, main
from qorqut_system import private_files

CALENDAR = {'factory': 'qorqut_google_calendar.extension:create', 'config': {}}
# A made-up value in the shape of a key. It is assembled from words so a secret scanner does not read it as a real one.
KEY = '-'.join(('made', 'up', 'treg', 'key', 'for', 'tests'))
OTHER_KEY = '-'.join(('another', 'made', 'up', 'treg', 'key'))
KEY_CONFLICT = ("treg's old key differs from the key it is set up with; the set-up key is kept and the old key file "
                "was left in config/treg-key.")
CEILING_CONFLICT = ("treg's old ceiling differs from the ceiling it is set up with; the set-up ceiling is kept and "
                    "the old one was saved in treg's private folder as carried-over.json.")


class TregCarryOverTests(unittest.TestCase):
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
        self.key_file = self.instance / 'config/treg-key'
        self.folder = self.instance / 'private/extensions/treg'
        self.setup = self.folder / 'setup.json'
        self.settings = self.folder / 'settings.json'

    def old_installation(self, key=None, ceiling=None):
        entry = {'factory': TREG_FACTORY, 'config': {} if ceiling is None else {'lookup_ceiling_usd': ceiling}}
        self.config.write_text(json.dumps({'extensions': [CALENDAR, entry]}))
        if key is not None:
            self.key_file.write_bytes((key + '\n').encode())
            os.chmod(self.key_file, 0o600)

    def selected(self):
        return json.loads(self.config.read_text())['extensions']

    def assert_private(self, path, mode):
        if os.name == "nt":
            # Windows keeps no modes: 0600 and 0700 are the protected access list that names this user alone.
            self.assertTrue(private_files.is_private_and_mine(private_files.stat_folder(path)))
        else:
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), mode)

    def assert_carried(self, key=None, ceiling=None):
        self.assertTrue(carry_over(self.instance))
        self.assertEqual(self.selected(), [CALENDAR])
        self.assertFalse(self.key_file.exists())
        self.assertEqual(self.setup.exists(), key is not None)
        if key is not None:
            self.assertEqual(json.loads(self.setup.read_bytes()), {'key': key})
            self.assert_private(self.setup, 0o600)
        self.assertEqual(self.settings.exists(), ceiling is not None)
        if ceiling is not None:
            self.assertEqual(json.loads(self.settings.read_bytes()), {'lookup_ceiling_usd': ceiling})
            self.assert_private(self.settings, 0o600)
        if self.folder.exists():
            for directory in (self.instance / 'private', self.instance / 'private/extensions', self.folder):
                self.assert_private(directory, 0o700)
        # The key is in the set-up's saved value only, never in another file, a log or an error.
        in_files = [path.relative_to(self.instance).as_posix() for path in self.instance.rglob('*')
                    if path.is_file() and KEY.encode() in path.read_bytes()]
        self.assertEqual(in_files, (['private/extensions/treg/setup.json'] if key == KEY else []))
        # A second start finds nothing to move and leaves a newer set-up alone.
        self.assertFalse(carry_over(self.instance))
        self.assertEqual(self.selected(), [CALENDAR])

    def test_a_kept_key_and_an_own_ceiling_are_carried_over(self):
        self.old_installation(KEY, 0.5)
        self.assert_carried(KEY, 0.5)

    def test_a_kept_key_without_an_own_ceiling_is_carried_over(self):
        self.old_installation(KEY)
        self.assert_carried(KEY)

    def test_an_own_ceiling_without_a_key_is_carried_over(self):
        self.old_installation(ceiling=0.5)
        self.assert_carried(None, 0.5)

    def test_an_entry_without_a_key_or_a_ceiling_is_removed(self):
        self.old_installation()
        self.assert_carried()
        self.assertFalse(self.folder.exists())

    def test_the_installation_that_never_had_treg_is_left_alone(self):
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
        self.assertIn(TREG_CARRY_FAILED, line)
        self.assertTrue(self.key_file.exists())
        self.assertEqual(stat.S_IMODE(self.key_file.stat().st_mode), 0o644)
        self.assertFalse(self.setup.exists())
        self.assertEqual(self.selected(), [CALENDAR])

    def carried(self):
        errors = io.StringIO()
        with redirect_stderr(errors):
            self.assertTrue(carry_over(self.instance))
        return errors.getvalue()

    @unittest.skipIf(sys.platform == "win32",
                     "Windows has no chmod: a file's access rules are not widened by its mode; the layer's own Windows "
                     "tests hold a file others may read")
    def test_a_private_folder_with_group_access_stops_the_writes_and_leaves_the_key_file(self):
        self.old_installation(KEY, 0.5)
        (self.instance / 'private').mkdir(mode=0o700)
        os.chmod(self.instance / 'private', 0o700)
        (self.instance / 'private/extensions').mkdir(mode=0o700)
        os.chmod(self.instance / 'private/extensions', 0o700)
        self.folder.mkdir(mode=0o755)
        os.chmod(self.folder, 0o755)
        line = self.carried()
        self.assertIn(TREG_CARRY_FAILED, line)
        self.assertTrue(self.key_file.exists())
        self.assertFalse(self.setup.exists())
        self.assertFalse(self.settings.exists())
        self.assertEqual(self.selected(), [CALENDAR, {'factory': TREG_FACTORY, 'config': {'lookup_ceiling_usd': 0.5}}])

    def test_a_set_up_file_that_cannot_be_read_leaves_the_old_key_file(self):
        self.old_installation(KEY)
        self.folder.mkdir(parents=True, mode=0o700)
        for directory in (self.instance / 'private', self.instance / 'private/extensions', self.folder):
            os.chmod(directory, 0o700)
        self.setup.write_bytes(b'not a set-up')
        os.chmod(self.setup, 0o600)
        line = self.carried()
        self.assertIn(TREG_CARRY_FAILED, line)
        self.assertTrue(self.key_file.exists())
        self.assertEqual(self.setup.read_bytes(), b'not a set-up')
        self.assertEqual(self.selected(), [CALENDAR])

    def test_a_selection_that_cannot_be_read_is_said_and_raises_nothing(self):
        self.config.write_text("not json")
        errors = io.StringIO()
        with redirect_stderr(errors):
            self.assertFalse(carry_over(self.instance))
        self.assertEqual(errors.getvalue().strip(), TREG_CARRY_FAILED)
        self.assertEqual(self.config.read_text(), "not json")

    def test_every_entry_that_names_treg_leaves(self):
        entry = {'factory': TREG_FACTORY, 'config': {'lookup_ceiling_usd': 0.5}}
        self.config.write_text(json.dumps({'extensions': [CALENDAR, entry, dict(entry)]}))
        self.assertTrue(carry_over(self.instance))
        self.assertEqual(self.selected(), [CALENDAR])
        self.assertEqual(json.loads(self.settings.read_bytes()), {'lookup_ceiling_usd': 0.5})

    def test_a_new_set_up_already_in_the_folder_is_not_replaced(self):
        self.old_installation(KEY, 0.5)
        self.folder.mkdir(parents=True, mode=0o700)
        os.chmod(self.instance / 'private', 0o700)
        os.chmod(self.instance / 'private/extensions', 0o700)
        os.chmod(self.folder, 0o700)
        for path, data in ((self.setup, b'{"key": "a-newer-key"}'), (self.settings, b'{"lookup_ceiling_usd": 0.3}')):
            path.write_bytes(data)
            os.chmod(path, 0o600)
        self.carried()
        self.assertEqual(self.setup.read_bytes(), b'{"key": "a-newer-key"}')
        self.assertEqual(self.settings.read_bytes(), b'{"lookup_ceiling_usd": 0.3}')
        self.assertTrue(self.key_file.exists())

    def test_the_selection_is_rewritten_as_the_launcher_writes_a_json_file(self):
        self.old_installation(KEY, 0.5)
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
        self.old_installation(KEY, 0.5)
        errors = io.StringIO()
        with redirect_stderr(errors):
            self.assertEqual(main(['--instance-root', str(self.instance)]), 0)
        self.assertEqual(errors.getvalue(), '')
        self.assertEqual(self.selected(), [CALENDAR])
        self.assertEqual(json.loads(self.setup.read_bytes()), {'key': KEY})
        self.assertFalse(self.key_file.exists())

    def test_main_exits_zero_and_says_the_fixed_line_when_something_unexpected_goes_wrong(self):
        errors = io.StringIO()
        with mock.patch.object(treg_carry_over, 'carry_over', side_effect=RuntimeError(KEY)), redirect_stderr(errors):
            self.assertEqual(main(['--instance-root', str(self.instance)]), 0)
        self.assertEqual(errors.getvalue().strip(), TREG_CARRY_FAILED)
        self.assertNotIn(KEY, errors.getvalue())

    def test_settings_write_failure_keeps_the_entry_and_retries_the_ceiling(self):
        self.old_installation(KEY, 0.25)
        write_private = treg_carry_over._write_private

        def fail_settings(folder, name, data):
            if name == 'settings.json':
                raise OSError('settings write failed')
            return write_private(folder, name, data)

        with mock.patch.object(treg_carry_over, '_write_private', side_effect=fail_settings):
            line = self.carried()
        selected_after_failure = self.selected()
        key_safe = self.key_file.exists() or (self.setup.exists() and json.loads(self.setup.read_bytes()) == {'key': KEY})
        retried = carry_over(self.instance)
        third_start = carry_over(self.instance)

        self.assertEqual(len(selected_after_failure), 2)
        self.assertEqual(selected_after_failure[1]['config']['lookup_ceiling_usd'], 0.25)
        self.assertTrue(key_safe)
        self.assertIn(TREG_CARRY_FAILED, line)
        self.assertTrue(retried)
        self.assertFalse(third_start)
        self.assertTrue(json.loads(self.setup.read_bytes()) == {'key': KEY})
        self.assertEqual(json.loads(self.settings.read_bytes()), {'lookup_ceiling_usd': 0.25})
        self.assertEqual(self.selected(), [CALENDAR])
        self.assertFalse(self.key_file.exists())

    def test_setup_write_failure_still_writes_settings_and_retries_the_key(self):
        self.old_installation(KEY, 0.25)
        write_private = treg_carry_over._write_private

        def fail_setup(folder, name, data):
            if name == 'setup.json':
                raise OSError('setup write failed')
            return write_private(folder, name, data)

        with mock.patch.object(treg_carry_over, '_write_private', side_effect=fail_setup):
            line = self.carried()
        settings_after_failure = self.settings.read_bytes() if self.settings.exists() else None
        old_key_safe = self.key_file.exists() and self.key_file.read_text().strip() == KEY
        self.assertTrue(carry_over(self.instance))
        self.assertFalse(carry_over(self.instance))

        self.assertIsNotNone(settings_after_failure)
        self.assertEqual(json.loads(settings_after_failure), {'lookup_ceiling_usd': 0.25})
        self.assertTrue(old_key_safe)
        self.assertIn(TREG_CARRY_FAILED, line)
        self.assertTrue(json.loads(self.setup.read_bytes()) == {'key': KEY})
        self.assertEqual(json.loads(self.settings.read_bytes()), {'lookup_ceiling_usd': 0.25})
        self.assertEqual(self.selected(), [CALENDAR])
        self.assertFalse(self.key_file.exists())

    def test_selection_write_failure_retries_after_staging_both_values(self):
        self.old_installation(KEY, 0.25)
        atomic_write = treg_carry_over.atomic_write

        def fail_selection(path, data, **kwargs):
            if path == self.config:
                raise OSError('selection write failed')
            return atomic_write(path, data, **kwargs)

        with mock.patch.object(treg_carry_over, 'atomic_write', side_effect=fail_selection):
            line = self.carried()
        self.assertEqual(self.selected()[1]['config']['lookup_ceiling_usd'], 0.25)
        self.assertTrue(json.loads(self.setup.read_bytes()) == {'key': KEY})
        self.assertEqual(json.loads(self.settings.read_bytes()), {'lookup_ceiling_usd': 0.25})
        self.assertIn(TREG_CARRY_FAILED, line)
        self.assertTrue(carry_over(self.instance))
        self.assertFalse(carry_over(self.instance))
        self.assertEqual(self.selected(), [CALENDAR])
        self.assertEqual(json.loads(self.settings.read_bytes()), {'lookup_ceiling_usd': 0.25})
        self.assertFalse(self.key_file.exists())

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

    def test_an_old_entry_without_a_ceiling_does_not_create_settings(self):
        self.old_installation(KEY)
        self.assertTrue(carry_over(self.instance))
        self.assertFalse(self.settings.exists())
        self.assertTrue(json.loads(self.setup.read_bytes()) == {'key': KEY})
        self.assertFalse(self.key_file.exists())

    def test_matching_destinations_are_left_unchanged_and_sources_retired(self):
        self.old_installation(KEY, 0.25)
        self.folder.mkdir(parents=True, mode=0o700)
        for directory in (self.instance / 'private', self.instance / 'private/extensions', self.folder):
            os.chmod(directory, 0o700)
        setup = json.dumps({'key': KEY}, indent=2).encode()
        settings = b'{ "lookup_ceiling_usd": 0.25 }\n'
        for path, data in ((self.setup, setup), (self.settings, settings)):
            path.write_bytes(data)
            os.chmod(path, 0o600)
        output, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            self.assertTrue(carry_over(self.instance))
        self.assertTrue(self.setup.read_bytes() == setup)
        self.assertEqual(self.settings.read_bytes(), settings)
        self.assertEqual(self.selected(), [CALENDAR])
        self.assertFalse(self.key_file.exists())
        self.assertEqual(output.getvalue(), '')
        self.assertEqual(errors.getvalue(), '')

    def test_different_destination_key_leaves_the_old_key_without_printing_either(self):
        self.old_installation(KEY)
        self.folder.mkdir(parents=True, mode=0o700)
        for directory in (self.instance / 'private', self.instance / 'private/extensions', self.folder):
            os.chmod(directory, 0o700)
        setup = json.dumps({'key': OTHER_KEY}).encode()
        self.setup.write_bytes(setup)
        os.chmod(self.setup, 0o600)
        output, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            self.assertTrue(carry_over(self.instance))
        lines = output.getvalue() + errors.getvalue()
        self.assertTrue(self.setup.read_bytes() == setup)
        self.assertTrue(self.key_file.exists())
        self.assertTrue(self.key_file.read_text().strip() == KEY)
        self.assertEqual(self.selected(), [CALENDAR])
        self.assertIn(KEY_CONFLICT, lines)
        self.assertNotIn(TREG_CARRY_FAILED, lines)
        self.assertFalse(KEY in lines)
        self.assertFalse(OTHER_KEY in lines)

    def test_a_key_conflict_and_a_real_failure_together_say_both_lines(self):
        self.old_installation(KEY, 0.25)
        self.folder.mkdir(parents=True, mode=0o700)
        for directory in (self.instance / 'private', self.instance / 'private/extensions', self.folder):
            os.chmod(directory, 0o700)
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
        self.assertEqual(self.selected()[1]['config']['lookup_ceiling_usd'], 0.25)
        self.assertIn(KEY_CONFLICT, lines)
        self.assertIn(TREG_CARRY_FAILED, lines)
        self.assertFalse(KEY in lines)
        self.assertFalse(OTHER_KEY in lines)

    def test_different_destination_ceiling_is_kept_and_the_old_one_saved_once(self):
        self.old_installation(ceiling=0.25)
        self.folder.mkdir(parents=True, mode=0o700)
        for directory in (self.instance / 'private', self.instance / 'private/extensions', self.folder):
            os.chmod(directory, 0o700)
        settings = b'{ "lookup_ceiling_usd": 0.50 }\n'
        self.settings.write_bytes(settings)
        os.chmod(self.settings, 0o600)
        output, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            self.assertTrue(carry_over(self.instance))
        saved = self.folder / 'carried-over.json'
        self.assertEqual(self.settings.read_bytes(), settings)
        self.assertEqual(json.loads(saved.read_bytes()), {'lookup_ceiling_usd': 0.25})
        self.assert_private(saved, 0o600)
        self.assertEqual(self.selected(), [CALENDAR])
        self.assertIn(CEILING_CONFLICT, output.getvalue() + errors.getvalue())
        with mock.patch.object(treg_carry_over, '_write_private', wraps=treg_carry_over._write_private) as write:
            self.assertFalse(carry_over(self.instance))
        write.assert_not_called()
        self.assertEqual(json.loads(saved.read_bytes()), {'lookup_ceiling_usd': 0.25})

    def test_invalid_existing_settings_leaves_the_entry_and_file(self):
        self.old_installation(ceiling=0.25)
        self.folder.mkdir(parents=True, mode=0o700)
        for directory in (self.instance / 'private', self.instance / 'private/extensions', self.folder):
            os.chmod(directory, 0o700)
        self.settings.write_bytes(b'not json')
        os.chmod(self.settings, 0o600)
        line = self.carried()
        self.assertEqual(self.settings.read_bytes(), b'not json')
        self.assertEqual(self.selected()[1]['config']['lookup_ceiling_usd'], 0.25)
        self.assertIn(TREG_CARRY_FAILED, line)

    def test_invalid_settings_do_not_hold_back_a_matching_key(self):
        self.old_installation(KEY, 0.25)
        self.folder.mkdir(parents=True, mode=0o700)
        for directory in (self.instance / 'private', self.instance / 'private/extensions', self.folder):
            os.chmod(directory, 0o700)
        self.setup.write_bytes(json.dumps({'key': KEY}).encode())
        self.settings.write_bytes(b'not json')
        for path in (self.setup, self.settings):
            os.chmod(path, 0o600)
        line = self.carried()
        self.assertFalse(self.key_file.exists())
        self.assertEqual(self.settings.read_bytes(), b'not json')
        self.assertEqual(self.selected()[1]['config']['lookup_ceiling_usd'], 0.25)
        self.assertIn(TREG_CARRY_FAILED, line)

    def test_an_unreadable_old_key_is_kept_even_with_a_saved_key(self):
        self.old_installation('invalid')
        self.folder.mkdir(parents=True, mode=0o700)
        for directory in (self.instance / 'private', self.instance / 'private/extensions', self.folder):
            os.chmod(directory, 0o700)
        self.setup.write_bytes(json.dumps({'key': KEY}).encode())
        os.chmod(self.setup, 0o600)
        line = self.carried()
        self.assertTrue(self.key_file.exists())
        self.assertIn(TREG_CARRY_FAILED, line)

    def test_a_conflict_saved_on_an_earlier_start_is_not_rewritten(self):
        self.old_installation(ceiling=0.25)
        self.folder.mkdir(parents=True, mode=0o700)
        for directory in (self.instance / 'private', self.instance / 'private/extensions', self.folder):
            os.chmod(directory, 0o700)
        saved = self.folder / 'carried-over.json'
        saved_bytes = b'{ "lookup_ceiling_usd": 0.25 }\n'
        self.settings.write_bytes(b'{"lookup_ceiling_usd": 0.5}')
        saved.write_bytes(saved_bytes)
        for path in (self.settings, saved):
            os.chmod(path, 0o600)
        line = self.carried()
        self.assertEqual(saved.read_bytes(), saved_bytes)
        self.assertEqual(self.selected(), [CALENDAR])
        self.assertIn(CEILING_CONFLICT, line)

    def test_an_unusable_saved_conflict_is_not_overwritten_or_retired(self):
        for saved_bytes in (b'not json', b'{"lookup_ceiling_usd": 0.75}'):
            with self.subTest(saved=saved_bytes):
                self.old_installation(ceiling=0.25)
                self.folder.mkdir(parents=True, mode=0o700, exist_ok=True)
                for directory in (self.instance / 'private', self.instance / 'private/extensions', self.folder):
                    os.chmod(directory, 0o700)
                saved = self.folder / 'carried-over.json'
                self.settings.write_bytes(b'{"lookup_ceiling_usd": 0.5}')
                saved.write_bytes(saved_bytes)
                for path in (self.settings, saved):
                    os.chmod(path, 0o600)
                line = self.carried()
                self.assertEqual(saved.read_bytes(), saved_bytes)
                self.assertEqual(len(self.selected()), 2)
                self.assertEqual(self.selected()[1]['config']['lookup_ceiling_usd'], 0.25)
                self.assertIn(TREG_CARRY_FAILED, line)
                self.assertNotIn(CEILING_CONFLICT, line)

    @unittest.skipIf(sys.platform == 'win32', 'Windows has no chmod: mode does not widen file access')
    def test_a_nonprivate_saved_conflict_is_not_overwritten_or_retired(self):
        self.old_installation(ceiling=0.25)
        self.folder.mkdir(parents=True, mode=0o700)
        for directory in (self.instance / 'private', self.instance / 'private/extensions', self.folder):
            os.chmod(directory, 0o700)
        saved = self.folder / 'carried-over.json'
        saved_bytes = b'{"lookup_ceiling_usd": 0.25}'
        self.settings.write_bytes(b'{"lookup_ceiling_usd": 0.5}')
        os.chmod(self.settings, 0o600)
        saved.write_bytes(saved_bytes)
        os.chmod(saved, 0o644)
        line = self.carried()
        self.assertEqual(saved.read_bytes(), saved_bytes)
        self.assertEqual(stat.S_IMODE(saved.stat().st_mode), 0o644)
        self.assertEqual(len(self.selected()), 2)
        self.assertIn(TREG_CARRY_FAILED, line)

    def test_different_old_ceilings_leave_all_entries_without_writing_settings(self):
        entries = [CALENDAR, {'factory': TREG_FACTORY, 'config': {'lookup_ceiling_usd': 0.25}},
                   {'factory': TREG_FACTORY, 'config': {'lookup_ceiling_usd': 0.5}}]
        selection = json.dumps({'extensions': entries}).encode()
        self.config.write_bytes(selection)
        line = self.carried()
        self.assertEqual(self.config.read_bytes(), selection)
        self.assertFalse(self.settings.exists())
        self.assertFalse((self.folder / 'carried-over.json').exists())
        self.assertIn(TREG_CARRY_FAILED, line)

    def test_a_ceiling_in_a_later_old_entry_is_carried(self):
        entries = [CALENDAR, {'factory': TREG_FACTORY, 'config': {}},
                   {'factory': TREG_FACTORY, 'config': {'lookup_ceiling_usd': 0.25}}]
        self.config.write_text(json.dumps({'extensions': entries}))
        self.assertTrue(carry_over(self.instance))
        self.assertEqual(self.selected(), [CALENDAR])
        self.assertEqual(json.loads(self.settings.read_bytes()), {'lookup_ceiling_usd': 0.25})

    def test_unexpected_key_write_failure_does_not_skip_the_ceiling_or_expose_the_key(self):
        self.old_installation(KEY, 0.25)
        write_private = treg_carry_over._write_private

        def fail_setup(folder, name, data):
            if name == 'setup.json':
                raise RuntimeError('setup write failed')
            return write_private(folder, name, data)

        output, errors = io.StringIO(), io.StringIO()
        with mock.patch.object(treg_carry_over, '_write_private', side_effect=fail_setup), \
                redirect_stdout(output), redirect_stderr(errors):
            self.assertTrue(carry_over(self.instance))
        lines = output.getvalue() + errors.getvalue()
        self.assertFalse(KEY in lines)
        self.assertIn(TREG_CARRY_FAILED, lines)
        self.assertEqual(json.loads(self.settings.read_bytes()), {'lookup_ceiling_usd': 0.25})
        self.assertTrue(self.key_file.exists())


if __name__ == '__main__':
    unittest.main()
