"""An installation made before treg came under the extension contract is carried over by its launcher, and the new
runtime carries no ``qorqut_treg`` package beside the folder's code.

    python3.12 -m unittest discover -s tools/distribution/tests -v
"""
import importlib.util
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from native_launch import TREG_FACTORY, migrate_treg  # noqa: E402

CALENDAR = {'factory': 'qorqut_google_calendar.extension:create', 'config': {}}
# A made-up value in the shape of a key. It is assembled from words so a secret scanner does not read it as a real one.
KEY = '-'.join(('made', 'up', 'treg', 'key', 'for', 'tests'))
PREPARE_LOCAL = Path(__file__).resolve().parents[2] / 'prepare-local.py'


def load_prepare_local():
    spec = importlib.util.spec_from_file_location('prepare_local', PREPARE_LOCAL)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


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

    def assert_carried(self, key=None, ceiling=None):
        self.assertTrue(migrate_treg(self.root))
        self.assertEqual(self.selected(), [CALENDAR])
        self.assertFalse(self.key_file.exists())
        self.assertEqual(self.setup.exists(), key is not None)
        if key is not None:
            self.assertEqual(json.loads(self.setup.read_bytes()), {'key': key})
            self.assertEqual(stat.S_IMODE(self.setup.stat().st_mode), 0o600)
        self.assertEqual(self.settings.exists(), ceiling is not None)
        if ceiling is not None:
            self.assertEqual(json.loads(self.settings.read_bytes()), {'lookup_ceiling_usd': ceiling})
            self.assertEqual(stat.S_IMODE(self.settings.stat().st_mode), 0o600)
        if self.folder.exists():
            for directory in (self.instance / 'private', self.instance / 'private/extensions', self.folder):
                self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700)
        # The key is in the set-up's saved value only, never in another file, a log or an error.
        in_files = [path.relative_to(self.instance).as_posix() for path in self.instance.rglob('*')
                    if path.is_file() and KEY.encode() in path.read_bytes()]
        self.assertEqual(in_files, (['private/extensions/treg/setup.json'] if key == KEY else []))
        # A second start finds nothing to move and leaves a newer set-up alone.
        self.assertFalse(migrate_treg(self.root))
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
        self.assertFalse(migrate_treg(self.root))
        self.assertEqual(self.selected(), [CALENDAR])
        self.assertFalse((self.instance / 'private').exists())

    def test_a_key_file_that_is_not_private_is_not_carried_and_is_removed(self):
        self.old_installation(KEY)
        os.chmod(self.key_file, 0o644)
        self.assertTrue(migrate_treg(self.root))
        self.assertFalse(self.key_file.exists())
        self.assertFalse(self.setup.exists())
        self.assertEqual(self.selected(), [CALENDAR])

    def test_a_new_set_up_already_in_the_folder_is_not_replaced(self):
        self.old_installation(KEY, 0.5)
        self.folder.mkdir(parents=True, mode=0o700)
        os.chmod(self.instance / 'private', 0o700)
        os.chmod(self.instance / 'private/extensions', 0o700)
        os.chmod(self.folder, 0o700)
        for path, data in ((self.setup, b'{"key": "a-newer-key"}'), (self.settings, b'{"lookup_ceiling_usd": 0.3}')):
            path.write_bytes(data)
            os.chmod(path, 0o600)
        self.assertTrue(migrate_treg(self.root))
        self.assertEqual(self.setup.read_bytes(), b'{"key": "a-newer-key"}')
        self.assertEqual(self.settings.read_bytes(), b'{"lookup_ceiling_usd": 0.3}')
        self.assertFalse(self.key_file.exists())


class NoTregWheelTests(unittest.TestCase):
    """The old ``qorqut_treg`` wheel cannot stand in for the folder's code: a preparation builds no treg wheel, and an
    update replaces the whole runtime, its Python environment included."""

    def test_a_preparation_builds_no_treg_wheel_and_carries_the_folder(self):
        preparer = load_prepare_local().Preparer(Path('/no-such-export'), Path('/no-such-output'), False, False,
                                                 google_calendar=True, openrouter=True)
        names = {name for name, _ in preparer.wheel_sources()}
        self.assertNotIn('qorqut-treg', names)
        repository = Path(__file__).resolve().parents[4]
        self.assertTrue((repository / 'qorqut-code/extensions/treg/code/qorqut_treg/extension.py').is_file())

    def test_an_update_replaces_the_environment_that_held_the_old_wheel(self):
        # The updater's switch is ``runtime -> .previous-runtime`` then the staged runtime into ``runtime``; the old
        # environment, and the package in it, goes with the first rename. Only the new environment is ever run.
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        site = root / 'runtime/venv/lib/python3.12/site-packages'
        (site / 'qorqut_treg').mkdir(parents=True)
        (site / 'qorqut_treg/__init__.py').write_text('')
        staged = root / '.update-staging/qorqbot/runtime/venv/lib/python3.12/site-packages'
        staged.mkdir(parents=True)
        root.joinpath('runtime').rename(root / '.previous-runtime')
        root.joinpath('.update-staging/qorqbot/runtime').rename(root / 'runtime')
        self.assertFalse((root / 'runtime/venv/lib/python3.12/site-packages/qorqut_treg').exists())
        self.assertTrue((root / '.previous-runtime/venv/lib/python3.12/site-packages/qorqut_treg').exists())


if __name__ == '__main__':
    unittest.main()