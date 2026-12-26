"""The app build places the release's built-in extension bundles into the source copy it packages.

    python3.12 -m unittest discover -s tools/distribution/tests -p test_native_build_bundles.py -v

The prepared folder is a small stand-in with a sealed source manifest; the audit, the library download, the agents' browser
download and the schema query are stand-ins too. The bundle is built from the real treg folder.
"""
import hashlib
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest import mock

from qorqut.bootstrap import extension_bundle as reading

CODE = Path(__file__).resolve().parents[3]
DISTRIBUTION = CODE / 'tools' / 'distribution'
TREG = CODE / 'extensions' / 'treg'
NETWORK = CODE / 'app' / 'tests' / 'fixtures' / 'extension-contract' / 'network'
sys.path.insert(0, str(CODE / 'app' / 'tests'))
sys.path.insert(0, str(DISTRIBUTION))
import builtin_bundles  # noqa: E402
import native_build  # noqa: E402
import runtime_source  # noqa: E402
from test_extension_deps import make_wheel  # noqa: E402

VERSION = '1.7.0'
EXTENSIONS = 'src/qorqut-code/extensions'


def tool(name):
    spec = importlib.util.spec_from_file_location(name, DISTRIBUTION / f'{name}.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


class BuildWithBundlesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temporary = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temporary.cleanup)
        cls.root = Path(temporary.name).resolve()
        builder = tool('extension_bundle')
        cls.treg = cls.root / 'treg-1.0.0-any.tar.gz'
        builder.build_folder(TREG, 'any', cls.treg)
        with tarfile.open(cls.treg, 'r:gz') as archive:
            cls.treg_files = {name.split('/', 1)[1]: digest
                              for name, digest in json.load(archive.extractfile(reading.HEADER))['files'].items()}
        source = cls.root / 'linux-source' / 'treg'
        shutil.copytree(TREG, source)
        project = source / 'code' / 'pyproject.toml'
        project.write_text(project.read_text().replace('"qorqut-core==1.3.0.dev0"]',
                                                       '"qorqut-core==1.3.0.dev0", "qorqbot-plat==2.0"]'))
        (source / 'code' / 'constraints.txt').write_text('qorqbot-plat==2.0\n')
        wheel = make_wheel(cls.root, name='qorqbot-plat', version='2.0', tag='cp312-cp312-manylinux_2_17_x86_64',
                           files={'qorqbot_plat/__init__.py': b'VALUE = 1\n'})
        cls.linux = cls.root / 'treg-1.0.0-linux-x86_64.tar.gz'
        builder.build_folder(source, 'linux-x86_64', cls.linux, [wheel])
        network = cls.root / 'network-source' / 'network'
        shutil.copytree(NETWORK, network)
        manifest = network / 'extension.yaml'
        manifest.write_text(manifest.read_text().replace('delivery: downloadable', 'delivery: built-in'))
        cls.network = cls.root / 'network-1.0.0-any.tar.gz'
        builder.build_folder(network, 'any', cls.network)

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.work = Path(temporary.name).resolve()
        self.prepared = self.work / 'prepared'
        self.snapshot = runtime_source.load_snapshot()
        self.prepare()
        self.bundles = self.work / 'bundles'
        self.bundles.mkdir()
        self.write_listing([self.entry(self.treg, 'treg')])

    def prepare(self):
        """A prepared folder: a sealed source copy with an old treg folder and one other extension, and its receipt."""
        src = self.prepared / 'src'
        code = src / 'qorqut-code'
        for name in ('LICENSE', 'LICENSE-SCOPE.md', 'LICENSES/Apache-2.0.txt', 'RELEASE-LICENSES.json'):
            write(code / name, 'notice\n')
        write(code / 'app' / 'requirements.txt', '--require-hashes\nexample==1.0 --hash=sha256:' + '0' * 64 + '\n')
        write(code / 'extensions' / 'treg' / 'extension.yaml', 'old source copy\n')
        write(code / 'extensions' / 'treg' / 'code' / 'old_only.py', 'OLD = 1\n')
        write(code / 'extensions' / 'other' / 'extension.yaml', 'another extension\n')
        components = [{'name': 'qorqut-code', 'destination': 'qorqut-code', 'commit': '1' * 40, 'tree': '2' * 40,
                       'snapshot_sha256': '0' * 64}]
        components[0]['snapshot_sha256'] = self.snapshot.component_digest(src, components[0], components)
        (src / 'SOURCE-MANIFEST.json').write_bytes(self.snapshot.canonical({'format': 1, 'components': components}) + b'\n')
        _, digest = self.snapshot.validate_export(src)
        (self.prepared / 'wheels').mkdir()
        receipt = {'format': 1, 'state': 'prepared-not-configured', 'selection': {}, 'source_components': components,
                   'source_manifest_sha256': digest, 'wheels': [], 'environments': {'venv': {'packages': {}}}}
        (self.prepared / 'PREPARATION-RECEIPT.json').write_text(json.dumps(receipt, indent=2) + '\n')

    def entry(self, source, ext_id, requires='>=1.7.0', platform='any'):
        target = self.bundles / source.name
        shutil.copyfile(source, target)
        return {'id': ext_id, 'version': '1.0.0', 'platform': platform, 'file': target.name,
                'sha256': reading.checksum(target), 'size': target.stat().st_size,
                'requires': {'qorqbot': requires, 'extensions': []}}

    def write_listing(self, entries):
        (self.bundles / 'builtin-bundles.json').write_text(
            json.dumps({'format': 1, 'app_version': VERSION, 'bundles': entries}))

    def build(self, *extra, target='ubuntu24-x86_64', name='out'):
        """Run the build with stand-ins for the audit, the library download, the browser tool download and the schema query."""
        self.output, self.report = self.work / name, self.work / (name + '-report.json')
        arguments = ['--prepared', str(self.prepared), '--output', str(self.output), '--report', str(self.report),
                     '--version', VERSION, '--target', target, *extra]
        audit = {'findings': [], 'source_manifest_sha256': '0' * 64}
        with mock.patch.object(runtime_source, 'audit_prepared', return_value=audit), \
                mock.patch.object(native_build, 'ship_agent_browser'), \
                mock.patch.object(subprocess, 'run', return_value=subprocess.CompletedProcess([], 0)), \
                mock.patch.object(subprocess, 'check_output', return_value='["host", "1", "digest"]'):
            native_build.main(arguments)
        return self.output / 'qorqbot' / 'runtime'

    def tree(self, folder):
        return {path.relative_to(folder).as_posix(): sha256(path) for path in sorted(folder.rglob('*')) if path.is_file()}

    def test_the_payloads_treg_folder_is_the_bundles_files(self):
        runtime = self.build('--builtin-bundles', str(self.bundles))
        placed = self.tree(runtime / EXTENSIONS / 'treg')
        self.assertEqual(placed, self.treg_files)
        self.assertNotIn('code/old_only.py', placed)
        self.assertEqual((runtime / EXTENSIONS / 'other' / 'extension.yaml').read_text(), 'another extension\n')
        payload = json.loads((runtime / 'PAYLOAD.json').read_text())
        recorded = {name.split('treg/', 1)[1]: digest for name, digest in payload['files'].items()
                    if name.startswith(EXTENSIONS + '/treg/')}
        self.assertEqual(recorded, self.treg_files)
        self.assertEqual(payload['files'][EXTENSIONS + '/other/extension.yaml'], sha256(runtime / EXTENSIONS / 'other' / 'extension.yaml'))

    def test_the_source_manifest_and_the_receipt_describe_the_placed_folders(self):
        runtime = self.build('--builtin-bundles', str(self.bundles))
        manifest, digest = self.snapshot.validate_export(runtime / 'src')
        self.assertEqual(digest, sha256(runtime / 'src' / 'SOURCE-MANIFEST.json'))
        before = json.loads((self.prepared / 'src' / 'SOURCE-MANIFEST.json').read_text())['components'][0]
        after = manifest['components'][0]
        self.assertNotEqual(after['snapshot_sha256'], before['snapshot_sha256'])
        self.assertEqual({key: after[key] for key in ('name', 'destination', 'commit', 'tree')},
                         {key: before[key] for key in ('name', 'destination', 'commit', 'tree')})
        receipt = json.loads((runtime / 'PREPARATION-RECEIPT.json').read_text())
        self.assertEqual(receipt['source_components'], manifest['components'])
        self.assertEqual(receipt['source_manifest_sha256'], digest)
        self.assertEqual(receipt['wheels'], [])

    def test_the_prepared_input_is_left_as_it_was(self):
        before = self.tree(self.prepared)
        self.build('--builtin-bundles', str(self.bundles))
        self.assertEqual(self.tree(self.prepared), before)

    def test_an_extension_the_source_copy_lacks_is_placed_and_sealed(self):
        self.write_listing([self.entry(self.treg, 'treg'), self.entry(self.network, 'network')])
        runtime = self.build('--builtin-bundles', str(self.bundles))
        self.assertTrue((runtime / EXTENSIONS / 'network' / 'extension.yaml').is_file())
        self.assertEqual(self.tree(runtime / EXTENSIONS / 'treg'), self.treg_files)
        self.snapshot.validate_export(runtime / 'src')

    def test_the_build_target_and_version_reach_the_placement(self):
        self.assertEqual(set(native_build.BUNDLE_PLATFORMS), set(native_build.TARGETS))
        for target, platform in (('ubuntu24-x86_64', 'linux-x86_64'), ('macos14-arm64', 'mac-arm64'),
                                 ('macos14-x86_64', 'mac-x86_64')):
            with self.subTest(target=target):
                self.assertEqual(native_build.BUNDLE_PLATFORMS[target], platform)
                with mock.patch.object(builtin_bundles, 'place', wraps=builtin_bundles.place) as place:
                    self.build('--builtin-bundles', str(self.bundles), target=target, name=target)
                place.assert_called_once()
                self.assertEqual(place.call_args.kwargs, {'platform': platform, 'app_version': VERSION})
                self.assertEqual(place.call_args.args[0], self.bundles / 'builtin-bundles.json')

    def test_a_bundle_that_refuses_the_version_fails_the_build_and_writes_nothing(self):
        self.write_listing([self.entry(self.treg, 'treg', requires='>=9.0.0')])
        with self.assertRaisesRegex(ValueError, 'does not admit this app version'):
            self.build('--builtin-bundles', str(self.bundles))
        self.assertFalse(self.report.exists())
        self.assertEqual(list(self.output.rglob('*.tar.gz')), [])
        self.assertEqual(list(self.output.rglob('PAYLOAD.json')), [])
        self.assertFalse((self.work / 'out-report-downloads').exists())

    def test_a_bundle_for_another_platform_fails_the_build_and_writes_nothing(self):
        self.write_listing([self.entry(self.linux, 'treg', platform='linux-x86_64')])
        with self.assertRaisesRegex(ValueError, 'no bundle for this platform'):
            self.build('--builtin-bundles', str(self.bundles), target='macos14-arm64')
        self.assertFalse(self.report.exists())
        self.assertEqual(list(self.output.rglob('*.tar.gz')), [])
        self.assertEqual(list(self.output.rglob('PAYLOAD.json')), [])

    def test_a_missing_listing_fails_the_build_and_writes_nothing(self):
        (self.bundles / 'builtin-bundles.json').unlink()
        with self.assertRaisesRegex(ValueError, 'cannot be read'):
            self.build('--builtin-bundles', str(self.bundles))
        self.assertFalse(self.report.exists())
        self.assertEqual(list(self.output.rglob('PAYLOAD.json')), [])

    def test_without_the_option_nothing_changes(self):
        with mock.patch.object(builtin_bundles, 'place') as place:
            runtime = self.build()
        place.assert_not_called()
        self.assertEqual(self.tree(runtime / EXTENSIONS / 'treg'),
                         {'extension.yaml': hashlib.sha256(b'old source copy\n').hexdigest(),
                          'code/old_only.py': hashlib.sha256(b'OLD = 1\n').hexdigest()})
        for name in ('src/SOURCE-MANIFEST.json', 'PREPARATION-RECEIPT.json'):
            self.assertEqual((runtime / name).read_bytes(), (self.prepared / name).read_bytes())


if __name__ == '__main__':
    unittest.main()
