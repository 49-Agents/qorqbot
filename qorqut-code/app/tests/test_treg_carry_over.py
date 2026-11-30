"""An installation made before treg came under the extension contract is carried over by
``qorqut.bootstrap.treg_carry_over``, which the launcher runs with the installation's own Python: the old key and
ceiling go into treg's private folder, the old entry and key file leave, and whatever cannot be carried stays exactly
where it is."""
from contextlib import redirect_stderr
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
        self.assertEqual(self.selected(), [CALENDAR])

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
        self.assertTrue(carry_over(self.instance))
        self.assertEqual(self.setup.read_bytes(), b'{"key": "a-newer-key"}')
        self.assertEqual(self.settings.read_bytes(), b'{"lookup_ceiling_usd": 0.3}')
        self.assertFalse(self.key_file.exists())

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


if __name__ == '__main__':
    unittest.main()
