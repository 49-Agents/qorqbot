#!/usr/bin/env python3
"""Assemble a native folder download using system tools and standard Python wheels.

Build tooling only. Input is a prepare-local output of the filtered export. Never point this at an initialized installation.
No venv, configuration, HOME, build log or instance is copied from either input.

With --bundled-tools (the output of macos_tools.py, built on the same Mac chip) the package is self-contained:
it ships a ready-made Python environment in runtime/venv and git and the agents' browser tool in
runtime/native, so nothing is installed or built on the user's Mac.

With --builtin-bundles (a folder holding the release builder's builtin-bundles.json and the bundle files it names) the
built-in extensions the listing places are taken from those bundles instead of from the source copy's folders. This needs
the app on the import path, as the release tools do.
"""
import argparse
import base64
import csv
from email.parser import BytesParser
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile

import guides
import payload_signing

sys.path.append(str(Path(__file__).resolve().parents[1]))
import python_lock

# Development folders that no shipped wheel carries.
DEV = {'tests', 'test', '__tests__', '__pycache__', '.github', '.git', '.gitlab', '.pytest_cache'}
TARGETS = {'ubuntu24-x86_64': ('Ubuntu 24.04 x86_64', None),
           'macos14-arm64': ('macOS 14+ Apple silicon', 'macosx_14_0_arm64'),
           'macos14-x86_64': ('macOS 14+ Intel', 'macosx_14_0_x86_64')}
# The extension bundle format's platform word for each target.
BUNDLE_PLATFORMS = {'ubuntu24-x86_64': 'linux-x86_64', 'macos14-arm64': 'mac-arm64', 'macos14-x86_64': 'mac-x86_64'}
# Parts of the shipped Python that Qorqbot never loads; the python program has the interpreter linked in.
_PYTHON_UNUSED = (
    'include', 'share', 'lib/pkgconfig', 'lib/libpython3.12.dylib',
    *('lib/python3.12/' + name for name in ('test', 'idlelib', 'tkinter', 'turtledemo', 'turtle.py', 'lib2to3',
                                            'ensurepip', 'pydoc_data', 'config-3.12-darwin')))
_PYTHON_UNUSED_PATTERNS = (
    'lib/tcl*', 'lib/tk*', 'lib/itcl*', 'lib/thread*', 'lib/libtcl*', 'lib/libtk*',
    'lib/python3.12/lib-dynload/_tkinter*', 'bin/idle*', 'bin/2to3*', 'bin/pydoc*')
# A start line that runs the python3.12 beside the script, wherever the folder is unpacked.
_RELOCATABLE = b'#!/bin/sh\n\'\'\'exec\' "$(dirname -- "$0")/python3.12" "$0" "$@"\n\' \'\'\'\n'
LAUNCHER = """#!/bin/sh
set -eu
root=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd -P)
python=${QORQUT_PYTHON:-}
if [ -z "$python" ]; then
    # A self-contained package runs on the Python it ships; other packages use this computer's Python 3.12.
    for own in "$root/runtime" "$root/.previous-runtime"; do
        if [ -d "$own/native" ] && [ -x "$own/venv/bin/python3.12" ]; then python="$own/venv/bin/python3.12"; break; fi
    done
fi
python=${python:-python3.12}
if ! command -v "$python" >/dev/null 2>&1; then
    # Everything missing is named at once, with one command that installs it all.
    if command -v git >/dev/null 2>&1; then
        echo "Qorqbot: Python 3.12 with venv support is required. Install it with this command, then run ./qorqbot again:" >&2
        git=
    else
        echo "Qorqbot: Python 3.12 with venv support and Git are required. Install them with this command, then run ./qorqbot again:" >&2
        git=" git"
    fi
    if [ "$(uname -s)" = Darwin ]; then
        echo "  brew install python@3.12$git" >&2
    else
        echo "  sudo apt install python3.12 python3.12-venv$git" >&2
    fi
    exit 1
fi
unset PYTHONHOME PYTHONPATH
if [ "${1-}" = update ]; then
    shift
    updater="$root/runtime"
    if [ ! -d "$updater" ]; then updater="$root/.previous-runtime"; fi
    exec "$python" -I -B "$updater/update.py" "$@"
fi
if [ "${1-}" = extension-install ]; then
    shift
    exec "$python" -I -B "$root/runtime/extension_install.py" "$@"
fi
exec "$python" -I -B "$root/runtime/launch.py" "$@"
"""


def _sha256(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def _remove(path):
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)


def _write_json(path, value):
    path.write_text(json.dumps(value, indent=2) + '\n')


def _mac_chip(target_or_tag):
    return 'arm64' if target_or_tag.endswith('arm64') else 'x86_64'


def relocate_scripts(venv):
    """Replace the build machine's Python in the start line of each command in venv/bin; returns their names."""
    marker = str(venv / 'bin/python').encode()
    changed = []
    for script in sorted((venv / 'bin').iterdir()):
        if script.is_symlink() or not script.is_file():
            continue
        with script.open('rb') as stream:
            head = stream.read(4096)
        if not head.startswith(b'#!') or marker not in head:
            continue
        first, _, rest = script.read_bytes().partition(b'\n')
        # For a long path pip writes a shell line that starts Python, closed by a line holding ' '''.
        if first.rstrip() == b'#!/bin/sh':
            _, known, rest = rest.partition(b"' '''\n")
        else:
            known = marker in first
        if not known:
            raise ValueError('Unrecognized command start in ' + script.name)
        script.write_bytes(_RELOCATABLE + rest)
        changed.append(script.name)
    return changed


def _ready_made_environment(tools, runtime, platform_tag):
    """Install the package's libraries into the shipped Python now, so nothing is installed on the user's Mac."""
    venv = runtime / 'venv'
    shutil.copytree(tools / 'python', venv, symlinks=True)
    for name in _PYTHON_UNUSED:
        _remove(venv / name)
    for pattern in _PYTHON_UNUSED_PATTERNS:
        for path in venv.glob(pattern):
            _remove(path)
    for cache in list(venv.rglob('__pycache__')):
        shutil.rmtree(cache)
    with tempfile.TemporaryDirectory(prefix='qorqbot-build-home-') as home:
        env = {'PATH': '/usr/bin:/bin', 'HOME': home, 'LANG': 'C.UTF-8', 'PIP_CONFIG_FILE': os.devnull,
               'PIP_NO_INDEX': '1', 'PIP_DISABLE_PIP_VERSION_CHECK': '1', 'PIP_CACHE_DIR': str(Path(home, 'pip-cache')),
               'PYTHONDONTWRITEBYTECODE': '1'}

        def python(*arguments, env=env, **options):
            return subprocess.run([venv / 'bin/python3.12', *arguments], env=env, cwd=runtime.parent, check=True,
                                  **options)

        python('-I', '-B', '-m', 'pip', 'install', '--quiet', '--no-index', '--no-compile',
               '--find-links', runtime / 'wheelhouse', '--find-links', runtime / 'wheels',
               '--require-hashes', '-r', runtime / 'requirements.lock')
        python('-I', '-B', '-m', 'pip', 'check')
        scripts = relocate_scripts(venv)
        # Compiled files stay valid whatever the unpacked files' dates are; the launcher never writes its own.
        compiling = {key: value for key, value in env.items() if key != 'PYTHONDONTWRITEBYTECODE'}
        python('-I', '-m', 'compileall', '-q', '-j', '0', '--invalidation-mode', 'unchecked-hash',
               venv / 'lib/python3.12', env=compiling)
        built = python('-I', '-B', '-c',
                       'import platform, cryptography, pydantic_core, psutil, yaml; print(platform.machine())',
                       capture_output=True, text=True).stdout.strip()
    expected = _mac_chip(platform_tag)
    if built != expected:
        raise ValueError(f'The bundled tools are built for {built}; this package targets {expected}')
    return {'relocated_commands': scripts}


def _bundle_tools(tools, runtime, target):
    """git and the agents' browser tool into runtime/native; returns the tools' TOOLS.json."""
    native = runtime / 'native'
    shutil.copytree(tools / 'native', native, symlinks=True)
    shutil.copy2(tools / 'TOOLS.json', native / 'TOOLS.json')
    ship_agent_browser('Darwin', _mac_chip(target), native / 'bin/agent-browser', native / 'licenses/agent-browser.txt')
    return json.loads((tools / 'TOOLS.json').read_text())


def ship_agent_browser(system, machine, target, license_target):
    """The pinned browser tool for system/machine and its license; it is run once when built for this computer."""
    import native_launch
    name = native_launch.agent_browser_binary_name(system, machine)
    target.parent.mkdir(parents=True, exist_ok=True)
    license_target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='qorqbot-agent-browser-') as work:
        archive = Path(work, 'package.tgz')
        fetched = native_launch._download(native_launch.AGENT_BROWSER_URL, archive, native_launch.AGENT_BROWSER_LIMIT)
        if fetched != native_launch.AGENT_BROWSER_SHA512:
            raise ValueError('The agent-browser download does not match its pinned checksum')
        native_launch.extract_agent_browser(archive, name, target)
        with tarfile.open(archive, 'r:gz') as package:
            held = set(package.getnames())
            for member in ('package/LICENSE', 'package/LICENSE.md', 'package/LICENSE.txt'):
                if member in held:
                    license_target.write_bytes(package.extractfile(member).read())
                    break
    if native_launch.agent_browser_binary_name() != name:
        return
    check = subprocess.run([target, '--version'], capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL)
    if check.returncode or native_launch.AGENT_BROWSER_VERSION not in check.stdout:
        raise ValueError('The bundled agent-browser does not run on this machine')


# The WhatsApp helper is signed by its own build, so it is only checked here. Run without arguments it prints its usage
# and exits 1.
WHATSAPP_HELPER = 'src/qorqut-code/extensions/whatsapp/code/qorqut_whatsapp/bin/whatsapp-personal'
_STARTS = (
    ('git', ('native/bin/git', '--version')),
    ('agent-browser', ('native/bin/agent-browser', '--version')),
    ('Python with its compiled libraries',
     ('venv/bin/python3.12', '-I', '-B', '-c',
      'import ctypes, _cffi_backend, cryptography.hazmat.bindings._rust, pydantic_core._pydantic_core, '
      'psutil._psutil_osx, rpds, websockets.speedups, yaml._yaml')))


def sign_shipped_programs(runtime, identity):
    """Sign what no wheel brought, check every compiled file as Apple would, and that the programs still start."""
    native, venv = runtime / 'native', runtime / 'venv'
    signed = [*payload_signing.sign_tree(native, identity),
              *payload_signing.sign_tree(venv, identity, skip=(payload_signing.INSTALLED_PACKAGES,))]
    problems = [problem for folder in (native, venv, (runtime / WHATSAPP_HELPER).parent)
                for problem in payload_signing.check_tree(folder)]
    if problems:
        raise ValueError('Signing check failed:\n' + '\n'.join(problems[:20]))

    def start(*argv):
        return subprocess.run(list(argv), cwd=runtime.parent, env={'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8'},
                              capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL)

    for label, (program, *arguments) in _STARTS:
        result = start(runtime / program, *arguments)
        if result.returncode:
            raise ValueError(f'The signed {label} does not start (exit {result.returncode}): '
                             f'{(result.stderr or result.stdout)[-500:]}')
    if (runtime / WHATSAPP_HELPER).is_file():
        result = start(runtime / WHATSAPP_HELPER)
        if result.returncode < 0 or 'usage' not in result.stderr + result.stdout:
            raise ValueError(f'The signed WhatsApp helper does not start (exit {result.returncode}): '
                             f'{result.stderr[-500:]}')
    kinds = [kind for _, kind in signed]
    return {'programs': kinds.count('program'), 'libraries': kinds.count('library'),
            'files': sorted(str(path.relative_to(runtime)) for path, _ in signed)}


def strip_wheel(source, target, identity=None):
    """Rewrite a wheel without development trees and with a new RECORD; signs compiled files first if asked."""
    removed, kept = [], {}
    with zipfile.ZipFile(source) as wheel:
        for item in wheel.infolist():
            path = Path(item.filename)
            if path.is_absolute() or '..' in path.parts or item.filename in kept:
                raise ValueError('Unsafe or duplicate wheel member')
            if item.is_dir():
                continue
            if (DEV.intersection(path.parts) or path.suffix in {'.pyc', '.pyo'}
                    or path.name in {'RECORD', 'RECORD.jws', 'RECORD.p7s'}):
                removed.append(item.filename)
                continue
            data = wheel.read(item)
            if identity:
                data = payload_signing.sign_bytes(path.name, data, identity)
            kept[item.filename] = item, data
        records = [name for name in wheel.namelist() if name.endswith('.dist-info/RECORD')]
        if len(records) != 1:
            raise ValueError('Wheel needs exactly one RECORD')
    table = io.StringIO(newline='')
    rows = csv.writer(table, lineterminator='\n')
    with zipfile.ZipFile(target, 'w', zipfile.ZIP_DEFLATED) as wheel:
        for name, (item, data) in kept.items():
            wheel.writestr(item, data)
            digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode().rstrip('=')
            rows.writerow((name, 'sha256=' + digest, len(data)))
        rows.writerow((records[0], '', ''))
        wheel.writestr(records[0], table.getvalue())
    return {'file': source.name, 'original_sha256': _sha256(source), 'runtime_sha256': _sha256(target),
            'removed': removed}


def _place_builtin_bundles(runtime, folder, platform, version):
    """Swap the source copy's built-in extension folders for the listed bundles and seal manifest and receipt again."""
    import builtin_bundles
    import runtime_source
    snapshot = runtime_source.load_snapshot()
    source, listing = runtime / 'src', folder / builtin_bundles.LISTING
    ids = sorted({entry['id'] for entry in builtin_bundles._entries(listing)})
    manifest_file = source / 'SOURCE-MANIFEST.json'
    manifest = snapshot.validate_manifest(json.loads(manifest_file.read_text(), object_pairs_hook=snapshot.unique_object))
    components = manifest['components']
    holders = set()
    for ext_id in ids:
        relative = 'qorqut-code/extensions/' + ext_id
        owners = [c for c in components
                  if relative == c['destination'] or relative.startswith(c['destination'] + '/')]
        if not owners:
            raise ValueError(f'{relative} is not covered by a component of SOURCE-MANIFEST.json')
        holders.add(max(owners, key=lambda c: len(c['destination']))['name'])
    extensions = source / 'qorqut-code/extensions'
    for ext_id in ids:
        _remove(extensions / ext_id)
    builtin_bundles.place(listing, extensions, platform=platform, app_version=version)
    for component in components:
        if component['name'] in holders:
            component['snapshot_sha256'] = snapshot.component_digest(source, component, components)
    manifest_file.write_bytes(snapshot.canonical(manifest) + b'\n')
    sealed, digest = snapshot.validate_export(source)
    receipt_file = runtime / 'PREPARATION-RECEIPT.json'
    receipt = json.loads(receipt_file.read_text())
    receipt.update(source_components=sealed['components'], source_manifest_sha256=digest)
    _write_json(receipt_file, receipt)


def _locked_requirements(runtime):
    locked = []
    for folder in ('wheels', 'wheelhouse'):
        for path in sorted((runtime / folder).glob('*.whl')):
            with zipfile.ZipFile(path) as wheel:
                found = [name for name in wheel.namelist() if name.endswith('.dist-info/METADATA')]
                if len(found) != 1:
                    raise ValueError('Wheel needs one METADATA: ' + path.name)
                metadata = BytesParser().parsebytes(wheel.read(found[0]))
            # Initialization checks pip's direct-URL record of first-party wheels, which only a path requirement makes.
            requirement = (f'./runtime/wheels/{path.name}' if folder == 'wheels'
                           else f"{metadata['Name']}=={metadata['Version']}")
            locked.append(f'{requirement} --hash=sha256:{_sha256(path)}')
    return '\n'.join(sorted(locked)) + '\n'


def _dependencies(platform_name, browser_version, tools):
    """DEPENDENCIES.json; tools is TOOLS.json of a self-contained package, else None."""
    client = 'Claude Code and Codex, downloaded by Qorqbot from its Settings'
    tmux = 'only for the legacy Terminals mode; not bundled'
    value = {
        'platform': platform_name,
        'required': {'python': '3.12.x with venv/pip support', 'git': '2.43 or newer'},
        'optional': {'agent_client': client,
                     'browser': "Chrome: Qorqbot's own downloaded build or an installed Google Chrome",
                     'node': 'as required by the selected external client', 'tmux': tmux,
                     'desktop': 'Linux only: TigerVNC, Openbox, X11, D-Bus and keyring if a desktop is configured'},
        'python_libraries': 'requirements.lock', 'external_tools_bundled': False,
        'bundled': {'agent-browser': browser_version, 'details': 'tools/agent-browser, tools/licenses'}}
    if tools is not None:
        versions = tools['reported_versions']
        value |= {'required': {}, 'external_tools_bundled': True,
                  'bundled': {'python': versions['python'], 'git': versions['git'], 'agent-browser': browser_version,
                              'details': 'native/TOOLS.json, native/licenses'},
                  'optional': {'agent_client': client, 'browser': 'user-installed Google Chrome', 'tmux': tmux}}
    return value


def _public_header(member):
    member.uid = member.gid = member.mtime = 0
    member.uname = member.gname = ''
    member.pax_headers = {}
    return member


def _options(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    for flag, kind in (('--prepared', Path), ('--output', Path), ('--report', Path), ('--version', None)):
        parser.add_argument(flag, type=kind, required=True)
    parser.add_argument('--target', choices=tuple(TARGETS), default='ubuntu24-x86_64')
    parser.add_argument('--bundled-tools', type=Path,
                        help='macos_tools.py output for this Mac chip; makes the package self-contained')
    parser.add_argument('--builtin-bundles', type=Path,
                        help="folder with the release builder's builtin-bundles.json and the bundle files it names; "
                             'the built-in extensions it places come from them, not from the source copy')
    parser.add_argument('--sign-identity',
                        help='Developer ID Application certificate (name or SHA-1) that signs every program and '
                             'library in the package, as Apple notarization requires; needs --bundled-tools')
    return parser.parse_args(argv)


def main(argv=None):
    args = _options(argv)
    platform_name, platform_tag = TARGETS[args.target]
    if args.bundled_tools and (platform_tag is None or sys.platform != 'darwin'):
        raise ValueError('A self-contained package is built for a Mac target, on a Mac')
    if args.sign_identity and not args.bundled_tools:
        raise ValueError('Signing applies to a self-contained Mac package: add --bundled-tools')
    if not re.fullmatch(r'[0-9A-Za-z][0-9A-Za-z._-]{0,79}', args.version):
        raise ValueError('Invalid package version')
    prepared, output, report = (path.resolve() for path in (args.prepared, args.output, args.report))
    if output.exists() or report.exists():
        raise ValueError('Output and report must be new paths')
    if output.is_relative_to(prepared) or prepared.is_relative_to(output):
        raise ValueError('Build inputs and output must be disjoint')
    if report.is_relative_to(output):
        raise ValueError('The private report must be outside the package')

    import runtime_source
    source = prepared / 'src'
    runtime_source.load_snapshot().validate_export(source)
    receipt = json.loads((prepared / 'PREPARATION-RECEIPT.json').read_text())
    if receipt.get('state') != 'prepared-not-configured' or set(receipt['environments']) != {'venv'}:
        raise ValueError('Expected a core-only prepared environment')
    audit = runtime_source.audit_prepared(prepared)
    if audit['findings']:
        raise ValueError('Runtime source audit is not clean: ' + json.dumps(audit['findings'][:5]))

    package = output / 'qorqbot'
    runtime = package / 'runtime'
    runtime.mkdir(parents=True)
    shutil.copytree(source, runtime / 'src', symlinks=True)
    shutil.copytree(prepared / 'wheels', runtime / 'wheels')
    shutil.copy2(prepared / 'PREPARATION-RECEIPT.json', runtime / 'PREPARATION-RECEIPT.json')
    if args.builtin_bundles:
        _place_builtin_bundles(runtime, args.builtin_bundles.resolve(), BUNDLE_PLATFORMS[args.target], args.version)
    for row in receipt['wheels']:
        if _sha256(runtime / row['file']) != row['sha256']:
            raise ValueError('First-party wheel checksum mismatch: ' + row['file'])

    python = prepared / 'venv/bin/python'
    if platform_tag:
        system, machine = 'Darwin', _mac_chip(platform_tag)
        download_options = ['--platform', platform_tag, '--python-version', '3.12', '--implementation', 'cp',
                            '--abi', 'cp312']
    else:
        system, machine, download_options = 'Linux', 'x86_64', []
    downloads = report.parent / (report.stem + '-downloads')
    downloads.mkdir(parents=True, exist_ok=False)
    # From the lock the prepared environment was installed from: pip takes no other version and no other file.
    locked = downloads.with_suffix('.txt')
    requirements = (source / 'qorqut-code/app/requirements.txt').read_text(encoding='utf-8')
    locked.write_text(python_lock.for_platform(requirements, system.lower(), machine), encoding='utf-8')
    subprocess.run([python, '-I', '-m', 'pip', 'download', '--no-deps', '--dest', downloads, *download_options,
                    '-r', locked], check=True)
    (runtime / 'wheelhouse').mkdir()
    wheel_records = [strip_wheel(wheel, runtime / 'wheelhouse' / wheel.name, args.sign_identity)
                     for wheel in sorted(downloads.glob('*.whl'))]

    for script, shipped in (('native_launch', 'launch'), ('native_update', 'update'),
                            ('native_update_carry', 'update_carry'), ('native_extension', 'extension_install')):
        shutil.copy2(Path(__file__).with_name(script + '.py'), runtime / (shipped + '.py'))
    launcher = package / 'qorqbot'
    launcher.write_text(LAUNCHER)
    launcher.chmod(0o755)
    # Not at the top of the package: the updater of released versions refuses a file there that it does not know.
    guide = guides.package_guide('MACOS.md' if platform_tag else 'README.md', 'runtime/BACKUP-AND-RESTORE.txt')
    (runtime / 'README.txt').write_text(guide, encoding='utf-8')
    (runtime / 'BACKUP-AND-RESTORE.txt').write_text(guides.backup_guide(), encoding='utf-8')
    (package / 'README.txt').symlink_to('runtime/README.txt')
    # Links, so the notices follow the active runtime through updates and recovery.
    for name in ('LICENSE', 'LICENSE-SCOPE.md', 'LICENSES/Apache-2.0.txt', 'RELEASE-LICENSES.json'):
        notice = package / name
        notice.parent.mkdir(parents=True, exist_ok=True)
        notice.symlink_to(os.path.relpath(runtime / 'src/qorqut-code' / name, notice.parent))
    (runtime / 'requirements.lock').write_text(_locked_requirements(runtime))

    import native_launch
    bundled, tools, environment = {}, None, None
    if args.bundled_tools:
        tool_folder = args.bundled_tools.resolve()
        tools = _bundle_tools(tool_folder, runtime, args.target)
        environment = _ready_made_environment(tool_folder, runtime, platform_tag)
        if args.sign_identity:
            environment['signed'] = sign_shipped_programs(runtime, args.sign_identity)
    else:
        # The browser tool still ships, so agents can browse after a first launch without a network.
        ship_agent_browser(system, machine, runtime / 'tools/agent-browser',
                           runtime / 'tools/licenses/agent-browser.txt')
    _write_json(runtime / 'DEPENDENCIES.json',
                _dependencies(platform_name, native_launch.AGENT_BROWSER_VERSION, tools))
    if args.bundled_tools:
        bundled = {name: native_launch.tree_digest(runtime / name) for name in native_launch.BUNDLED_TREES}

    files = {}
    for path in sorted(runtime.rglob('*')):
        relative = path.relative_to(runtime)
        # A bundled tree has one digest in PAYLOAD.json instead of a line per file.
        if relative.parts[0] in bundled or not path.is_file():
            continue
        if not path.resolve().is_relative_to(runtime):
            raise ValueError('Runtime symlink escapes package: ' + str(path))
        files[str(relative)] = _sha256(path)
    schema = ('import json;from qorqut.composition.assembly import host_assembly;'
              'from qorqut.service.changes import ChangeFeed;'
              't=host_assembly(ChangeFeed()).target;print(json.dumps([t.name,t.version,t.digest]))')
    schema_target = json.loads(subprocess.check_output([python, '-I', '-c', schema], text=True))
    payload = {'format': 1, 'version': args.version, 'platform': args.target, 'schema_target': schema_target,
               'update': {'carry': 1}, 'files': files}
    if bundled:
        payload['bundled'] = bundled
    _write_json(runtime / 'PAYLOAD.json', payload)

    archive = output / f'qorqbot-{args.version}-{args.target}.tar.gz'
    with tarfile.open(archive, 'w:gz', compresslevel=6) as tar:
        tar.add(package, arcname='qorqbot', filter=_public_header)
    record = {'format': 1, 'version': args.version, 'platform': args.target, 'qualified': False,
              'external_tools_bundled': bool(args.bundled_tools), 'archive': str(archive),
              'sha256': _sha256(archive), 'third_party_wheels': wheel_records, 'source_audit': audit}
    if args.bundled_tools:
        record.update(bundled_tools=tools, bundled_digests=bundled, ready_made_environment=environment)
    _write_json(report, record)
    print(archive)


if __name__ == '__main__':
    main()
