"""The update carry tool in the layout a packaged runtime has: ``update_carry.py`` beside ``src/qorqut-system/src``.

The tool runs as the system Python with the standard library only (``-I -S -B``) while ``runtime/`` is replaced, so it
loads the system layer from the source tree that ships beside it. The checks run in a subprocess started that way, so
nothing but the packaged copy can supply the layer.
"""
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


DISTRIBUTION = Path(__file__).resolve().parents[1]
REPOSITORY = Path(__file__).resolve().parents[4]
TOOL = DISTRIBUTION / 'native_update_carry.py'
LAYER = REPOSITORY / 'qorqut-system/src/qorqut_system'

# Loads the tool from the packaged folder, moves that folder away as the updater does when it swaps ``runtime/``, then
# backs up, changes, restores and checks a small tree, and takes the instance lock twice.
SCRIPT = '''
import importlib.util, json, os, stat, sys
from pathlib import Path

runtime, work = Path(sys.argv[1]), Path(sys.argv[2])
spec = importlib.util.spec_from_file_location('update_carry_packaged', runtime / 'update_carry.py')
carry = importlib.util.module_from_spec(spec)
spec.loader.exec_module(carry)

assert Path(carry.private_files.__file__).is_relative_to(runtime), carry.private_files.__file__
assert Path(carry.locks.__file__).is_relative_to(runtime), carry.locks.__file__
assert 'psutil' not in sys.modules
assert str(runtime / 'src/qorqut-system/src') not in sys.path
runtime.rename(runtime.parent / 'replaced-runtime')    # the layer must already be loaded: nothing is imported later


def tree(path):
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode):
        return ['link', os.readlink(path)]
    if stat.S_ISREG(info.st_mode):
        return ['file', stat.S_IMODE(info.st_mode), path.read_bytes().decode()]
    return ['directory', stat.S_IMODE(info.st_mode), {item.name: tree(item) for item in sorted(path.iterdir())}]


instance = work / 'instance'
before = tree(instance / 'config')
record = {'carry': {'backup': carry.BACKUP, 'paths': ['config']}}
carry._backup(work, ['config'])

(instance / 'config/settings.json').write_text('changed')
(instance / 'config/settings.json').chmod(0o600)
(instance / 'config/sub/inner.txt').unlink()
(instance / 'config/sub/added.txt').write_text('added')
(instance / 'config/sub').chmod(0o700)
(instance / 'config/link').unlink()
(instance / 'config/link').symlink_to('elsewhere')
assert tree(instance / 'config') != before

carry.restore(work, record)
assert tree(instance / 'config') == before, tree(instance / 'config')
assert stat.S_IMODE((instance / 'config/sub').stat().st_mode) == 0o750

with open(work / 'one.lock', 'a') as first, open(work / 'one.lock', 'a') as second:
    carry._relock(first)
    carry._RELOCK_SECONDS = 0.05
    try:
        carry._relock(second)
    except carry.RestoreFailed:
        pass
    else:
        raise AssertionError('a held lock was taken a second time')
    carry.locks.release(first)
    carry._relock(second)
print(json.dumps({'ok': True}))
'''


class PackagedCarryTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix='carry-packaged-', dir='/tmp')
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.runtime = self.root / 'package/runtime'
        self.runtime.mkdir(parents=True)
        shutil.copy2(TOOL, self.runtime / 'update_carry.py')
        self.work = self.root / 'work'
        config = self.work / 'instance/config'
        (config / 'sub').mkdir(parents=True)
        (self.work / '.update-staging').mkdir()
        (config / 'settings.json').write_text('settings')
        (config / 'settings.json').chmod(0o640)
        (config / 'sub/inner.txt').write_text('inner')
        (config / 'sub/inner.txt').chmod(0o600)
        (config / 'sub').chmod(0o750)
        (config / 'link').symlink_to('settings.json')

    def package_layer(self):
        shutil.copytree(LAYER, self.runtime / 'src/qorqut-system/src/qorqut_system',
                        ignore=shutil.ignore_patterns('__pycache__'))

    def run_script(self):
        return subprocess.run([sys.executable, '-I', '-S', '-B', '-c', SCRIPT, str(self.runtime), str(self.work)],
                              capture_output=True, text=True, timeout=120)

    def test_loads_the_layer_beside_itself_and_carries_a_tree(self):
        self.package_layer()
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {'ok': True})

    def test_without_the_layer_beside_it_the_tool_does_not_load(self):
        result = self.run_script()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('ImportError', result.stderr)
        self.assertIn('The system layer source beside the update tool is missing', result.stderr)


if __name__ == '__main__':
    unittest.main()
