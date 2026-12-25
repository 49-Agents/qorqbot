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
from __future__ import annotations

import argparse
import base64
import csv
import hashlib
import io
from email.parser import BytesParser
import re
import json
import os
from pathlib import Path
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


def sha(path):
    h = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


DEV = {'tests', 'test', '__tests__', '__pycache__', '.github', '.git', '.gitlab', '.pytest_cache'}
TARGETS = {'ubuntu24-x86_64': ('Ubuntu 24.04 x86_64', None), 'macos14-arm64': ('macOS 14+ Apple silicon', 'macosx_14_0_arm64'),
           'macos14-x86_64': ('macOS 14+ Intel', 'macosx_14_0_x86_64')}
# The platform word of the extension bundle format (``linux-x86_64``, ``mac-arm64``) for each target.
BUNDLE_PLATFORMS = {'ubuntu24-x86_64': 'linux-x86_64', 'macos14-arm64': 'mac-arm64', 'macos14-x86_64': 'mac-x86_64'}
# Parts of the shipped Python that Qorqbot never loads: its test suite, the Tk user interface, the IDLE editor,
# C headers and the shared library (the python program has the interpreter linked in).
PYTHON_UNUSED = ('include', 'share', 'lib/pkgconfig', 'lib/libpython3.12.dylib', 'lib/python3.12/test',
                 'lib/python3.12/idlelib', 'lib/python3.12/tkinter', 'lib/python3.12/turtledemo',
                 'lib/python3.12/turtle.py', 'lib/python3.12/lib2to3', 'lib/python3.12/ensurepip',
                 'lib/python3.12/pydoc_data', 'lib/python3.12/config-3.12-darwin')
PYTHON_UNUSED_PATTERNS = ('lib/tcl*', 'lib/tk*', 'lib/itcl*', 'lib/thread*', 'lib/libtcl*', 'lib/libtk*',
                          'lib/python3.12/lib-dynload/_tkinter*', 'bin/idle*', 'bin/2to3*', 'bin/pydoc*')
RELOCATABLE_SCRIPT = b'#!/bin/sh\n\'\'\'exec\' "$(dirname -- "$0")/python3.12" "$0" "$@"\n\' \'\'\'\n'

# The ./qorqbot command of every package.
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


def remove(path):
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)


def relocate_scripts(venv):
    """pip writes the build machine's Python path into each command in venv/bin. Replace it with a start line
    that runs the python3.12 beside the command, so the commands work wherever the folder is unpacked."""
    marker = str(venv / 'bin/python').encode()
    changed = []
    for script in sorted((venv / 'bin').iterdir()):
        if script.is_symlink() or not script.is_file():
            continue
        with script.open('rb') as stream:
            head = stream.read(4096)
        if not head.startswith(b'#!') or marker not in head:
            continue
        data = script.read_bytes()
        first, _, rest = data.partition(b'\n')
        if first.rstrip() == b'#!/bin/sh':
            # pip's own form for a long path: a shell line that starts Python, closed by a line holding ' \'\'\'.
            _, closing, rest = rest.partition(b"' '''\n")
            if not closing:
                raise ValueError('Unrecognized command start in ' + script.name)
        elif marker not in first:
            raise ValueError('Unrecognized command start in ' + script.name)
        script.write_bytes(RELOCATABLE_SCRIPT + rest)
        changed.append(script.name)
    return changed


def ready_made_environment(tools, runtime, platform_tag):
    """Install the package's libraries into the shipped Python at build time and return what was done."""
    venv, package_root = runtime / 'venv', runtime.parent
    shutil.copytree(tools / 'python', venv, symlinks=True)
    for name in PYTHON_UNUSED:
        remove(venv / name)
    for pattern in PYTHON_UNUSED_PATTERNS:
        for path in venv.glob(pattern):
            remove(path)
    for cache in list(venv.rglob('__pycache__')):
        shutil.rmtree(cache)
    python = venv / 'bin/python3.12'
    with tempfile.TemporaryDirectory(prefix='qorqbot-build-home-') as home:
        env = {'PATH': '/usr/bin:/bin', 'HOME': home, 'LANG': 'C.UTF-8', 'PIP_CONFIG_FILE': os.devnull, 'PIP_NO_INDEX': '1',
               'PIP_DISABLE_PIP_VERSION_CHECK': '1', 'PIP_CACHE_DIR': str(Path(home) / 'pip-cache'), 'PYTHONDONTWRITEBYTECODE': '1'}
        # The same command a Linux package runs on the user's computer, run here once for everyone.
        subprocess.run([python, '-I', '-B', '-m', 'pip', 'install', '--quiet', '--no-index', '--no-compile',
                        '--find-links', runtime / 'wheelhouse', '--find-links', runtime / 'wheels',
                        '--require-hashes', '-r', runtime / 'requirements.lock'], env=env, cwd=package_root, check=True)
        subprocess.run([python, '-I', '-B', '-m', 'pip', 'check'], env=env, cwd=package_root, check=True)
        scripts = relocate_scripts(venv)
        # Compiled files that stay valid whatever the unpacked files' dates are; the launcher never writes its own.
        subprocess.run([python, '-I', '-m', 'compileall', '-q', '-j', '0', '--invalidation-mode', 'unchecked-hash',
                        venv / 'lib/python3.12'], env={key: value for key, value in env.items() if key != 'PYTHONDONTWRITEBYTECODE'},
                       cwd=package_root, check=True)
        machine = subprocess.run([python, '-I', '-B', '-c', 'import platform, cryptography, pydantic_core, psutil, yaml; print(platform.machine())'],
                                 env=env, cwd=package_root, check=True, capture_output=True, text=True).stdout.strip()
    expected = 'arm64' if platform_tag.endswith('arm64') else 'x86_64'
    if machine != expected:
        raise ValueError(f'The bundled tools are built for {machine}; this package targets {expected}')
    return {'relocated_commands': scripts}


def bundle_tools(tools, runtime, target):
    """Copy git and the agents' browser tool into runtime/native."""
    import native_launch
    native = runtime / 'native'
    shutil.copytree(tools / 'native', native, symlinks=True)
    shutil.copy2(tools / 'TOOLS.json', native / 'TOOLS.json')
    machine = 'arm64' if target.endswith('arm64') else 'x86_64'
    ship_agent_browser('Darwin', machine, native / 'bin/agent-browser', native / 'licenses/agent-browser.txt')
    return json.loads((tools / 'TOOLS.json').read_text())


def ship_agent_browser(system, machine, target, license_target):
    """Put the pinned browser tool for ``system``/``machine`` at ``target`` and its license beside it. The download is checked
    against the pinned checksum, and the tool is run once when it was built for the computer doing the build."""
    import native_launch
    name = native_launch.agent_browser_binary_name(system, machine)
    for path in (target, license_target):
        path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='qorqbot-agent-browser-') as work:
        archive = Path(work) / 'package.tgz'
        if native_launch._download(native_launch.AGENT_BROWSER_URL, archive, native_launch.AGENT_BROWSER_LIMIT) != native_launch.AGENT_BROWSER_SHA512:
            raise ValueError('The agent-browser download does not match its pinned checksum')
        native_launch.extract_agent_browser(archive, name, target)
        with tarfile.open(archive, 'r:gz') as package:
            for member in ('package/LICENSE', 'package/LICENSE.md', 'package/LICENSE.txt'):
                if member in package.getnames():
                    license_target.write_bytes(package.extractfile(member).read())
                    break
    if native_launch.agent_browser_binary_name() != name:
        return
    check = subprocess.run([target, '--version'], capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL)
    if check.returncode != 0 or native_launch.AGENT_BROWSER_VERSION not in check.stdout:
        raise ValueError('The bundled agent-browser does not run on this machine')


SIGNED_PROGRAM_CHECKS = (
    (('native/bin/git', '--version'), 'git'),
    (('native/bin/agent-browser', '--version'), 'agent-browser'),
    (('venv/bin/python3.12', '-I', '-B', '-c',
      'import ctypes, _cffi_backend, cryptography.hazmat.bindings._rust, pydantic_core._pydantic_core, '
      'psutil._psutil_osx, rpds, websockets.speedups, yaml._yaml'), 'Python with its compiled libraries'),
)
# The WhatsApp helper is signed by its own build (extensions/whatsapp/tools/build.py) before prepare-local.py puts it into the
# WhatsApp extension folder of the source copy, so the source Apple's notary opens holds the signed program too. It is in
# neither ``native`` nor ``venv``, so its own folder is checked beside them. Run without arguments it prints its usage and
# exits 1.
WHATSAPP_HELPER = 'src/qorqut-code/extensions/whatsapp/code/qorqut_whatsapp/bin/whatsapp-personal'


def sign_shipped_programs(runtime, identity):
    """Sign the Python, git and agent-browser files that no wheel brought, then prove the package is ready for Apple.

    Compiled files of installed libraries were signed inside their wheels, and the WhatsApp helper by its own build, so
    they are only checked here. Every compiled file must read back as signed with the Developer ID certificate, a secure
    timestamp and (for a program) the hardened runtime, and the signed programs must still start: a missing entitlement
    shows up now, not on a user's Mac or after Apple's queue.
    """
    native, venv = runtime / 'native', runtime / 'venv'
    signed = (payload_signing.sign_tree(native, identity)
              + payload_signing.sign_tree(venv, identity, skip=(payload_signing.INSTALLED_PACKAGES,)))
    problems = (payload_signing.check_tree(native) + payload_signing.check_tree(venv)
                + payload_signing.check_tree((runtime / WHATSAPP_HELPER).parent))
    if problems:
        raise ValueError('Signing check failed:\n' + '\n'.join(problems[:20]))
    for command, label in SIGNED_PROGRAM_CHECKS:
        argv = [runtime / command[0], *command[1:]]
        result = subprocess.run(argv, cwd=runtime.parent, env={'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8'},
                                capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL)
        if result.returncode != 0:
            raise ValueError(f'The signed {label} does not start (exit {result.returncode}): {(result.stderr or result.stdout)[-500:]}')
    if (runtime / WHATSAPP_HELPER).is_file():
        result = subprocess.run([runtime / WHATSAPP_HELPER], cwd=runtime.parent, env={'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8'},
                                capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL)
        if result.returncode < 0 or 'usage' not in result.stderr + result.stdout:
            raise ValueError(f'The signed WhatsApp helper does not start (exit {result.returncode}): {result.stderr[-500:]}')
    return {'programs': sum(kind == 'program' for _, kind in signed), 'libraries': sum(kind == 'library' for _, kind in signed),
            'files': sorted(str(path.relative_to(runtime)) for path, _ in signed)}


def strip_wheel(source, target, identity=None):
    """Strip third-party test/development trees and regenerate the wheel RECORD.

    The original wheel hash stays in the private build report. License files and
    metadata are retained, and pip verifies the new RECORD at installation.
    With a Developer ID identity, each compiled file in the wheel is signed first, so the RECORD
    and the recorded wheel hash describe the signed files (Apple's notary opens wheels too).
    """
    removed, files = [], {}
    with zipfile.ZipFile(source) as wheel:
        for item in wheel.infolist():
            path = Path(item.filename)
            if path.is_absolute() or '..' in path.parts or item.filename in files:
                raise ValueError('Unsafe or duplicate wheel member')
            if item.is_dir():
                continue
            if (set(path.parts) & DEV or path.suffix in {'.pyc', '.pyo'}
                    or path.name in {'RECORD', 'RECORD.jws', 'RECORD.p7s'}):
                removed.append(item.filename)
                continue
            data = wheel.read(item)
            if identity:
                data = payload_signing.sign_bytes(path.name, data, identity)
            files[item.filename] = (item, data)
        records = [name for name in wheel.namelist() if name.endswith('.dist-info/RECORD')]
        if len(records) != 1:
            raise ValueError('Wheel needs exactly one RECORD')
    output = io.StringIO(newline='')
    writer = csv.writer(output, lineterminator='\n')
    with zipfile.ZipFile(target, 'w', zipfile.ZIP_DEFLATED) as wheel:
        for name, (item, data) in files.items():
            wheel.writestr(item, data)
            digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode().rstrip('=')
            writer.writerow((name, 'sha256=' + digest, len(data)))
        writer.writerow((records[0], '', ''))
        wheel.writestr(records[0], output.getvalue())
    return {'file': source.name, 'original_sha256': sha(source), 'runtime_sha256': sha(target), 'removed': removed}


def place_builtin_bundles(runtime, folder, platform, version):
    """Replace the source copy's folders of the built-in extensions that the bundle listing in ``folder`` places with the
    bundles' files, then seal the copy's source manifest and its preparation receipt again for them.

    ``runtime`` holds the copy (``src``) and its receipt. The listing and its bundles are checked by
    ``builtin_bundles.place`` for ``platform`` and the app ``version``; any refusal stops the build. The manifest's content
    digest changes only for the components that hold a placed folder; their commit and tree stay the export's. Returns the
    placed extension ids.
    """
    import builtin_bundles
    import runtime_source
    snapshot = runtime_source.load_snapshot()
    source, listing = runtime / 'src', folder / builtin_bundles.LISTING
    ids = sorted({entry['id'] for entry in builtin_bundles._entries(listing)})
    manifest_file = source / 'SOURCE-MANIFEST.json'
    manifest = snapshot.validate_manifest(json.loads(manifest_file.read_text(), object_pairs_hook=snapshot.unique_object))
    holders = set()
    for ext_id in ids:
        relative = 'qorqut-code/extensions/' + ext_id
        owners = [c for c in manifest['components'] if relative == c['destination'] or relative.startswith(c['destination'] + '/')]
        if not owners:
            raise ValueError(f'{relative} is not covered by a component of SOURCE-MANIFEST.json')
        holders.add(max(owners, key=lambda c: len(c['destination']))['name'])
    extensions = source / 'qorqut-code/extensions'
    for ext_id in ids:
        remove(extensions / ext_id)
    builtin_bundles.place(listing, extensions, platform=platform, app_version=version)
    for component in manifest['components']:
        if component['name'] in holders:
            component['snapshot_sha256'] = snapshot.component_digest(source, component, manifest['components'])
    manifest_file.write_bytes(snapshot.canonical(manifest) + b'\n')
    sealed, digest = snapshot.validate_export(source)
    receipt_file = runtime / 'PREPARATION-RECEIPT.json'
    receipt = json.loads(receipt_file.read_text())
    receipt.update(source_components=sealed['components'], source_manifest_sha256=digest)
    receipt_file.write_text(json.dumps(receipt, indent=2) + '\n')
    return ids


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--prepared', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--report', type=Path, required=True)
    parser.add_argument('--version', required=True)
    parser.add_argument('--target', choices=tuple(TARGETS), default='ubuntu24-x86_64')
    parser.add_argument('--bundled-tools', type=Path, help='macos_tools.py output for this Mac chip; makes the package self-contained')
    parser.add_argument('--builtin-bundles', type=Path, help="folder with the release builder's builtin-bundles.json and the bundle "
                        'files it names; the built-in extensions it places come from them, not from the source copy')
    parser.add_argument('--sign-identity', help='Developer ID Application certificate (name or SHA-1) that signs every program and '
                        'library in the package, as Apple notarization requires; needs --bundled-tools')
    args = parser.parse_args(argv)
    platform_name, platform_tag = TARGETS[args.target]
    if args.bundled_tools and (platform_tag is None or sys.platform != 'darwin'):
        raise ValueError('A self-contained package is built for a Mac target, on a Mac')
    if args.sign_identity and not args.bundled_tools:
        raise ValueError('Signing applies to a self-contained Mac package: add --bundled-tools')
    if not re.fullmatch(r'[0-9A-Za-z][0-9A-Za-z._-]{0,79}', args.version):
        raise ValueError('Invalid package version')
    prepared, output, report = (p.resolve() for p in (args.prepared, args.output, args.report))
    if output.exists() or report.exists():
        raise ValueError('Output and report must be new paths')
    for a in (prepared,):
        if output.is_relative_to(a) or a.is_relative_to(output):
            raise ValueError('Build inputs and output must be disjoint')
    if report.is_relative_to(output):
        raise ValueError('The private report must be outside the package')
    import runtime_source
    source = prepared / 'src'
    runtime_source.load_snapshot().validate_export(source)
    receipt = json.loads((prepared / 'PREPARATION-RECEIPT.json').read_text())
    if receipt.get('state') != 'prepared-not-configured' or set(receipt['environments']) != {'venv'}:
        raise ValueError('Expected a core-only prepared environment')
    # One authoritative audit, including the prepared console entry points.
    audit = runtime_source.audit_prepared(prepared)
    # Qualification is handled by the release gate; this assembler never publishes.
    blockers = audit['findings']
    if blockers:
        raise ValueError('Runtime source audit is not clean: ' + json.dumps(blockers[:5]))
    runtime = output / 'qorqbot/runtime'
    runtime.mkdir(parents=True)
    shutil.copytree(source, runtime / 'src', symlinks=True)
    shutil.copytree(prepared / 'wheels', runtime / 'wheels')
    shutil.copy2(prepared / 'PREPARATION-RECEIPT.json', runtime / 'PREPARATION-RECEIPT.json')
    if args.builtin_bundles:
        place_builtin_bundles(runtime, args.builtin_bundles.resolve(), BUNDLE_PLATFORMS[args.target], args.version)
    for row in receipt['wheels']:
        if sha(runtime / row['file']) != row['sha256']:
            raise ValueError('First-party wheel checksum mismatch: ' + row['file'])
    python = prepared / 'venv/bin/python'
    download_options = []
    if platform_tag:
        download_options = ['--platform', platform_tag, '--python-version', '3.12', '--implementation', 'cp', '--abi', 'cp312']
    downloads = report.parent / (report.stem + '-downloads')
    downloads.mkdir(parents=True, exist_ok=False)
    # The packages come from the lock the prepared environment was installed from: pip takes no other version and no other file.
    system, machine = ('linux', 'x86_64') if platform_tag is None else ('darwin', 'arm64' if platform_tag.endswith('arm64') else 'x86_64')
    locked_packages = downloads.with_suffix('.txt')
    locked_packages.write_text(python_lock.for_platform((source / 'qorqut-code/app/requirements.txt').read_text(encoding='utf-8'),
                                                        system, machine), encoding='utf-8')
    subprocess.run([python, '-I', '-m', 'pip', 'download', '--no-deps', '--dest', downloads, *download_options,
                    '-r', locked_packages], check=True)
    (runtime / 'wheelhouse').mkdir()
    wheel_records = [strip_wheel(w, runtime / 'wheelhouse' / w.name, args.sign_identity) for w in sorted(downloads.glob('*.whl'))]
    shutil.copy2(Path(__file__).with_name('native_launch.py'), runtime / 'launch.py')
    shutil.copy2(Path(__file__).with_name('native_update.py'), runtime / 'update.py')
    shutil.copy2(Path(__file__).with_name('native_update_carry.py'), runtime / 'update_carry.py')
    shutil.copy2(Path(__file__).with_name('native_extension.py'), runtime / 'extension_install.py')
    launcher = output / 'qorqbot/qorqbot'
    launcher.write_text(LAUNCHER)
    launcher.chmod(0o755)
    guide = 'MACOS.md' if platform_tag else 'README.md'
    # Beside the code and not at the top: the updater of released versions refuses a file there that it does not know.
    (runtime / 'README.txt').write_text(guides.package_guide(guide, 'runtime/BACKUP-AND-RESTORE.txt'), encoding='utf-8')
    (runtime / 'BACKUP-AND-RESTORE.txt').write_text(guides.backup_guide(), encoding='utf-8')
    (output / 'qorqbot/README.txt').symlink_to('runtime/README.txt')
    for name in ('LICENSE', 'LICENSE-SCOPE.md', 'LICENSES/Apache-2.0.txt', 'RELEASE-LICENSES.json'):
        target = output / 'qorqbot' / name
        target.parent.mkdir(parents=True, exist_ok=True)
        # These links always follow the active runtime, including after an
        # update or recovery, so notices cannot silently lag behind its code.
        target.symlink_to(os.path.relpath(runtime / 'src/qorqut-code' / name, target.parent))
    locked = []
    for wheel_path in sorted((runtime / 'wheels').glob('*.whl')) + sorted((runtime / 'wheelhouse').glob('*.whl')):
        with zipfile.ZipFile(wheel_path) as wheel:
            paths = [n for n in wheel.namelist() if n.endswith('.dist-info/METADATA')]
            if len(paths) != 1:
                raise ValueError('Wheel needs one METADATA: ' + wheel_path.name)
            metadata = BytesParser().parsebytes(wheel.read(paths[0]))
        # First-party initialization verifies pip's direct-URL provenance against
        # the receipt wheel. A named find-links requirement does not produce it.
        requirement = ('./runtime/wheels/' + wheel_path.name if wheel_path.parent.name == 'wheels'
                       else f"{metadata['Name']}=={metadata['Version']}")
        locked.append(f"{requirement} --hash=sha256:{sha(wheel_path)}")
    (runtime / 'requirements.lock').write_text('\n'.join(sorted(locked)) + '\n')
    bundled, shipped_tools, environment_record = {}, None, None
    if args.bundled_tools:
        import native_launch
        tools = args.bundled_tools.resolve()
        shipped_tools = bundle_tools(tools, runtime, args.target)
        environment_record = ready_made_environment(tools, runtime, platform_tag)
        if args.sign_identity:
            environment_record['signed'] = sign_shipped_programs(runtime, args.sign_identity)
    else:
        # A package that uses the computer's own Python and git still ships the agents' browser tool: one program with
        # nothing to install around it, so agents can browse after a first launch without a network.
        import native_launch
        system, machine = (('Linux', 'x86_64') if platform_tag is None
                           else ('Darwin', 'arm64' if platform_tag.endswith('arm64') else 'x86_64'))
        ship_agent_browser(system, machine, runtime / 'tools/agent-browser', runtime / 'tools/licenses/agent-browser.txt')
    dependencies = {
        'platform': platform_name,
        'required': {'python': '3.12.x with venv/pip support', 'git': '2.43 or newer'},
        'optional': {'agent_client': 'Claude Code and Codex, downloaded by Qorqbot from its Settings',
                     'browser': "Chrome: Qorqbot's own downloaded build or an installed Google Chrome",
                     'node': 'as required by the selected external client',
                     'tmux': 'only for the legacy Terminals mode; not bundled',
                     'desktop': 'Linux only: TigerVNC, Openbox, X11, D-Bus and keyring if a desktop is configured'},
        'python_libraries': 'requirements.lock', 'external_tools_bundled': False,
        'bundled': {'agent-browser': native_launch.AGENT_BROWSER_VERSION, 'details': 'tools/agent-browser, tools/licenses'},
    }
    if args.bundled_tools:
        dependencies.update({
            'required': {}, 'external_tools_bundled': True,
            'bundled': {'python': shipped_tools['reported_versions']['python'],
                        'git': shipped_tools['reported_versions']['git'], 'agent-browser': native_launch.AGENT_BROWSER_VERSION,
                        'details': 'native/TOOLS.json, native/licenses'},
            'optional': {'agent_client': 'Claude Code and Codex, downloaded by Qorqbot from its Settings', 'browser': 'user-installed Google Chrome',
                         'tmux': 'only for the legacy Terminals mode; not bundled'}})
    (runtime / 'DEPENDENCIES.json').write_text(json.dumps(dependencies, indent=2) + '\n')
    if args.bundled_tools:
        bundled = {name: native_launch.tree_digest(runtime / name) for name in native_launch.BUNDLED_TREES}
    files = {}
    for path in sorted(runtime.rglob('*')):
        # The shipped environment and tools are covered by one digest each (PAYLOAD.json "bundled"), not listed file by file.
        if bundled and path.relative_to(runtime).parts[0] in bundled:
            continue
        if path.is_file():
            if not path.resolve().is_relative_to(runtime):
                raise ValueError('Runtime symlink escapes package: ' + str(path))
            files[str(path.relative_to(runtime))] = sha(path)
    schema_code = ('import json;from qorqut.composition.assembly import host_assembly;'
                   'from qorqut.service.changes import ChangeFeed;'
                   't=host_assembly(ChangeFeed()).target;print(json.dumps([t.name,t.version,t.digest]))')
    schema_target = json.loads(subprocess.check_output([python, '-I', '-c', schema_code], text=True))
    (runtime / 'PAYLOAD.json').write_text(json.dumps({'format': 1, 'version': args.version,
         'platform': args.target, 'schema_target': schema_target, 'update': {'carry': 1}, 'files': files,
         **({'bundled': bundled} if bundled else {})}, indent=2) + '\n')
    archive = output / ('qorqbot-' + args.version + '-' + args.target + '.tar.gz')
    def public_header(member):
        member.uid = member.gid = 0
        member.uname = member.gname = ''
        member.mtime = 0
        member.pax_headers = {}
        return member
    with tarfile.open(archive, 'w:gz', compresslevel=6) as tar:
        tar.add(output / 'qorqbot', arcname='qorqbot', filter=public_header)
    record = {'format': 1, 'version': args.version, 'platform': args.target, 'qualified': False,
              'external_tools_bundled': bool(args.bundled_tools), 'archive': str(archive),
              'sha256': sha(archive), 'third_party_wheels': wheel_records, 'source_audit': audit}
    if args.bundled_tools:
        record.update({'bundled_tools': shipped_tools, 'bundled_digests': bundled, 'ready_made_environment': environment_record})
    report.write_text(json.dumps(record, indent=2) + '\n')
    print(archive)


if __name__ == '__main__':
    main()
