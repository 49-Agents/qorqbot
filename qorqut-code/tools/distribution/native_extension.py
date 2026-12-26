#!/usr/bin/env python3
"""Install a checksummed local connector bundle while this folder is stopped."""
import argparse
import ast
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tarfile
import zipfile

try:
    import fcntl
except ImportError:  # Windows: take_lock uses the installed layer's lock there
    fcntl = None

# Empty: no connector is released as a bundle of this kind today.
FACTORIES = {}


def take_lock(stream):
    """Non-blocking exclusive lock; BlockingIOError when it is held."""
    if fcntl:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
    else:
        from qorqut_system import locks
        locks.acquire(stream, exclusive=True, wait=False)


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _shared_checks():
    """The bundle and wheel checks shared with the app; this file also runs alone as runtime/extension_install.py."""
    here = Path(__file__).absolute().parent
    for base in (here / 'src/qorqut-code', here.parent.parent):
        path = base / 'app/qorqut/bootstrap/extension_bundle.py'
        if path.is_file():
            return _load('qorqut_extension_bundle_checks', path)
    raise ImportError('The app source with the extension bundle checks is missing')


_shared = _shared_checks()
LIMIT = _shared.LIMIT
canonical_name = _shared.canonical_name
checksum = _shared.checksum
unique_object = _shared.unique_object
plain = _shared.plain
relative = _shared.relative
inspect_wheel = _shared.inspect_wheel


def read_json(path):
    return json.loads(Path(path).read_text(), object_pairs_hook=unique_object)


def _matches(pattern, value):
    return isinstance(value, str) and re.fullmatch(pattern, value)


def _digest(stream):
    return hashlib.file_digest(stream, 'sha256').hexdigest()


def manifest(value):
    if not (isinstance(value, dict) and set(value) == {'format', 'id', 'version', 'factory', 'wheels'}
            and type(value['format']) is int and value['format'] == 1):
        raise ValueError('Unsupported extension manifest')
    if value['id'] not in FACTORIES or value['factory'] != FACTORIES[value['id']]:
        raise ValueError('Unsupported extension factory')
    if not _matches(r'[A-Za-z0-9.!+_-]{1,64}', value['version']):
        raise ValueError('Invalid extension version')
    wheels = value['wheels']
    if not isinstance(wheels, list) or not 1 <= len(wheels) <= 100:
        raise ValueError('Extension bundle must contain 1–100 wheels')
    names = set()
    for wheel in wheels:
        if not (isinstance(wheel, dict) and set(wheel) == {'filename', 'sha256'}
                and _matches(r'[A-Za-z0-9_.+-]+\.whl', wheel['filename']) and len(wheel['filename']) <= 255
                and wheel['filename'] not in names and _matches(r'[a-f0-9]{64}', wheel['sha256'])):
            raise ValueError('Invalid or duplicate wheel declaration')
        names.add(wheel['filename'])
    return value


def inspect_bundle(archive, expected, destination=None):
    """Verifies the very file it then reads; extracts to destination only the declared regular files."""
    if not re.fullmatch(r'[a-f0-9]{64}', expected):
        raise ValueError('Supply the exact lowercase SHA-256 of the bundle')
    with Path(archive).open('rb') as stream:
        if _digest(stream) != expected:
            raise ValueError('Extension bundle checksum mismatch')
        stream.seek(0)
        with tarfile.open(fileobj=stream, mode='r:gz') as tar:
            members = tar.getmembers()
            if len(members) > 110 or sum(member.size for member in members) > LIMIT:
                raise ValueError('Extension bundle exceeds extraction limits')
            indexed = _shared.index_members(members, directories=('wheels',))
            header = indexed.get('EXTENSION.json')
            if header is None or not header.isfile() or header.size > 65536:
                raise ValueError('Missing or oversized EXTENSION.json')
            value = manifest(json.loads(tar.extractfile(header).read(), object_pairs_hook=unique_object))
            wheels = {'wheels/' + wheel['filename']: wheel['sha256'] for wheel in value['wheels']}
            required = {'EXTENSION.json', *wheels}
            if not required <= indexed.keys() <= required | {'wheels'}:
                raise ValueError('Archive contents differ from the extension manifest')
            for name, declared in wheels.items():
                if not indexed[name].isfile():
                    raise ValueError('A wheel must be an ordinary file')
                with tar.extractfile(indexed[name]) as body:
                    if _digest(body) != declared:
                        raise ValueError('Wheel checksum mismatch')
            if destination is not None:
                _shared.extract(tar, indexed, destination)
            return value


def _renders(code, site, extension_id, name, parameters):
    """Whether the definition at the dotted site calls render(_, extension_id, name, **parameters)."""
    nodes = [code]
    for symbol in site.split('.'):
        nodes = [child for node in nodes for child in getattr(node, 'body', ())
                 if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and child.name == symbol]
    return any(
        isinstance(call, ast.Call) and isinstance(call.func, ast.Name) and call.func.id == 'render'
        and len(call.args) == 3 and {keyword.arg for keyword in call.keywords} == parameters
        and all(isinstance(argument, ast.Constant) and argument.value == wanted
                for argument, wanted in zip(call.args[1:], (extension_id, name)))
        for node in nodes for call in ast.walk(node))


def inspect_resources(path, extension_id):
    """Checks the wheel's instruction contract; returns the entries whose prose the host's Agentic library supplies."""
    package = 'qorqut_' + extension_id
    factory, prefix = package + '/extension.py', package + '/resources/'
    with zipfile.ZipFile(path) as wheel:
        names = set(wheel.namelist())
        if not {prefix + 'index.json', factory} <= names:
            raise ValueError('Connector wheel lacks its instruction index or factory')
        raw = wheel.read(prefix + 'index.json')
        if len(raw) > 1 << 20:
            raise ValueError('Instruction index exceeds its limit')
        index = json.loads(raw, object_pairs_hook=unique_object)
        if not (isinstance(index, dict) and set(index) == {'schema_version', 'entries'}
                and type(index['schema_version']) is int and index['schema_version'] in (1, 2)
                and isinstance(index['entries'], list) and 1 <= len(index['entries']) <= 64):
            raise ValueError('Invalid connector instruction index')
        supplied = index['schema_version'] == 2
        code = ast.parse(wheel.read(factory).decode())
        if not any(isinstance(node, ast.FunctionDef) and node.name == 'create' for node in code.body):
            raise ValueError('Connector factory is missing')
        declared, ids = set(), set()
        for entry in index['entries']:
            if not isinstance(entry, dict) or set(entry) != {'id', 'path', 'parameters', 'source_site'}:
                raise ValueError('Invalid instruction declaration')
            name = entry['path']
            # A version 2 wheel must not carry the prose itself; a version 1 wheel must.
            if not (isinstance(name, str) and name.startswith(prefix) and name.endswith('.md')
                    and (name in names) != supplied and name not in declared and isinstance(entry['id'], str)
                    and entry['id'] not in ids and re.fullmatch(r'[a-z0-9][a-z0-9._-]{0,63}', entry['id'])):
                raise ValueError('Missing or duplicate declared instruction resource')
            relative(name)
            if not supplied:
                body = wheel.read(name)
                if len(body) > 1 << 20:
                    raise ValueError('Instruction resource exceeds its limit')
                body.decode()
            parameters, site = entry['parameters'], entry['source_site']
            if not (isinstance(parameters, list) and all(_matches(r'[A-Z][A-Z0-9_]*', item) for item in parameters)
                    and len(parameters) == len(set(parameters))
                    and isinstance(site, str) and site.startswith(factory + ':')):
                raise ValueError('Invalid instruction call-site declaration')
            if not _renders(code, site.split(':', 1)[1], extension_id, name, set(parameters)):
                raise ValueError('Instruction renderer does not match its declared source site')
            declared.add(name)
            ids.add(entry['id'])
        if any(name.startswith(prefix) and name.endswith('.md') and name not in declared for name in names):
            raise ValueError('Connector has undeclared instruction resources')
        return index['entries'] if supplied else []


# Run by the runtime's Python. The contract fixes both texts byte for byte: do not reformat them.
_CHECK_SOURCES = r'''
import json,sys
from qorqut_agentic.behavior.sources import seed_bytes
from qorqut.agentic.text import render_text
entries=json.load(sys.stdin)
for entry in entries:
    body=seed_bytes(sys.argv[1],entry['path'])
    render_text(body.decode('utf-8'),entry['parameters'],{name:'' for name in entry['parameters']})
print(json.dumps({'verified':len(entries)}))
'''
_CHECK_ENVIRONMENT = r'''
import importlib.metadata as m,json,sys
from pathlib import Path
from pip._vendor.packaging.requirements import Requirement
from pip._vendor.packaging.specifiers import SpecifierSet
from pip._vendor.packaging.tags import sys_tags
from pip._vendor.packaging.utils import canonicalize_name,parse_wheel_filename
from pip._vendor.packaging.version import Version
request=json.load(open(sys.argv[1])); wheels=request['wheels']; before=request['before']
installed={canonicalize_name(d.metadata['Name']):d.version for d in m.distributions() if d.metadata.get('Name')}
if before is None:
    before=installed
elif any(installed.get(name)!=version for name,version in before.items()):
    raise SystemExit('Installed baseline changed since the interrupted extension install')
merged=dict(installed)
owned={}; script_owners={}
for distribution in m.distributions():
    name=canonicalize_name(distribution.metadata.get('Name',''))
    if name in before:
        for path in distribution.files or ():
            owned[str(path)]=name
    for entry in distribution.entry_points:
        if entry.group in ('console_scripts','gui_scripts'):
            script_owners[entry.name]=name
incoming=set(); incoming_scripts=set()
for wheel in wheels:
    name=wheel['name']; version=wheel['version']
    if name in before:
        raise SystemExit('Bundle would replace an existing distribution: '+name)
    if name in installed and installed[name]!=version:
        raise SystemExit('Interrupted installation conflicts with installed distribution: '+name)
    if any(path in owned or path in incoming for path in wheel['files']):
        raise SystemExit('Wheel would overwrite another distribution file: '+name)
    for script in wheel['scripts']:
        if script in incoming_scripts or ((Path(sys.prefix)/'bin'/script).exists() and script_owners.get(script)!=name):
            raise SystemExit('Wheel would overwrite an existing launcher: '+script)
        incoming_scripts.add(script)
    incoming.update(wheel['files'])
    _,parsed,_,tags=parse_wheel_filename(wheel['filename'])
    if parsed != Version(version) or not tags.intersection(set(sys_tags())):
        raise SystemExit('Wheel is incompatible with this Python/platform runtime: '+name)
    if wheel['requires_python'] and Version('.'.join(map(str,sys.version_info[:3]))) not in SpecifierSet(wheel['requires_python']):
        raise SystemExit('Wheel requires another Python version: '+name)
    merged[name]=version
for wheel in wheels:
    for raw in wheel['requires']:
        req=Requirement(raw)
        if req.marker and not req.marker.evaluate({'extra':''}):continue
        name=canonicalize_name(req.name)
        if req.url or name not in merged or Version(merged[name]) not in req.specifier:
            raise SystemExit('Missing or incompatible offline dependency: '+str(req))
print(json.dumps({'installed_before':before}))
'''


def load_launcher(runtime):
    return _load('qorqbot_native_launcher', runtime / 'launch.py')


def _lock_or_refuse(stream, refusal):
    try:
        take_lock(stream)
    except BlockingIOError:
        raise ValueError(refusal) from None


def _private(info):
    return info.st_uid == os.getuid() and not info.st_mode & 0o077


def _configuration(config):
    if config is None:
        return {}
    config = plain(config)
    info = config.stat()
    if not (stat.S_ISREG(info.st_mode) and _private(info) and info.st_size <= 65536):
        raise ValueError('Extension config must be a private JSON file owned by this user')
    configured = read_json(config)
    if not isinstance(configured, dict):
        raise ValueError('Extension config must be a JSON object')
    return configured


def install(root, archive, expected, *, config=None, resume=False):
    root = plain(root)
    runtime, instance = plain(root / 'runtime'), plain(root / 'instance')
    value = inspect_bundle(archive, expected)
    launcher = load_launcher(runtime)
    os.umask(0o077)
    running = plain(root / '.run')
    running.mkdir(mode=0o700, exist_ok=True)
    with plain(running / 'app.lock').open('a') as app_lock:
        _lock_or_refuse(app_lock, 'Stop Qorqbot before installing an extension')
        launcher.require_completed_update(root)
        lifetime = plain(instance / 'operations/.runtime/instance-lifetime.lock')
        instance_lock = journal = None
        try:
            if lifetime.parent.is_dir():
                instance_lock = lifetime.open('a')
                _lock_or_refuse(instance_lock, 'Stop the running instance before installing an extension')
            env = launcher.environment(root, runtime / 'setup-state')
            for key in ('PIP_TARGET', 'PIP_PREFIX', 'PIP_ROOT', 'PIP_USER', 'PYTHONUSERBASE'):
                env.pop(key, None)
            env.update(PIP_CONFIG_FILE=os.devnull, PIP_NO_INDEX='1')
            launcher.require_no_terminal_agents(root, env)
            launcher.stop_managed_hosts(root, env)
            # macOS process inspection needs psutil from the prepared environment, which a fresh download lacks.
            launcher.prepare(root, env)
            launcher.stop_agent_browsers(root)
            if load_launcher(runtime).installation_processes(root):
                raise ValueError('Stop this installation’s remaining agents, browsers and helper processes before '
                                 'installing an extension')
            launcher.initialize(root, env)
            if instance_lock is None:
                instance_lock = lifetime.open('a')
                take_lock(instance_lock)

            base = plain(runtime / 'optional-install')
            base.mkdir(mode=0o700, exist_ok=True)
            for pending in map(plain, base.glob('*/install.json')):
                if pending.parent.name != expected and read_json(pending).get('phase') not in {'complete', 'refused'}:
                    raise ValueError('Another interrupted extension installation needs recovery first')
            stage = plain(base / expected)
            journal_path = plain(stage / 'install.json')

            def record(**changes):
                journal.update(changes)
                launcher.save_json(journal_path, journal)

            if stage.exists():
                if not resume or not journal_path.is_file():
                    raise ValueError('An extension installation already exists; use --resume with the identical bundle')
                journal = read_json(journal_path)
                if journal.get('bundle_sha256') != expected or journal.get('extension') != value:
                    raise ValueError('Interrupted installation does not match this bundle')
                if journal.get('phase') == 'complete':
                    print('This extension bundle is already installed.')
                    return 0
            else:
                if resume:
                    raise ValueError('No interrupted installation exists for this bundle')
                stage.mkdir(mode=0o700)
                inspect_bundle(archive, expected, stage)
                journal = {'format': 1, 'bundle_sha256': expected, 'extension': value, 'phase': 'staged',
                           'installed_before': None}
                record()

            wheels, staged = [], []
            for declaration in value['wheels']:
                path = plain(stage / 'wheels' / declaration['filename'])
                if checksum(path) != declaration['sha256']:
                    raise ValueError('Staged wheel checksum mismatch')
                staged.append(path)
                wheels.append(inspect_wheel(path))
            by_name = {wheel['name']: wheel for wheel in wheels}
            connector = 'qorqut-' + value['id']
            if len(by_name) != len(wheels) or by_name.get(connector, {}).get('version') != value['version']:
                raise ValueError('Bundle has duplicate distributions or lacks its declared connector version')

            python = runtime / 'venv/bin/python'

            def isolated(*arguments, **options):
                return subprocess.run([python, '-I', '-B', *arguments], env=env, cwd=root, **options)

            def logged(name, *commands):
                with plain(stage / name).open('ab') as log:
                    for command in commands:
                        isolated(*command, stdout=log, stderr=subprocess.STDOUT, check=True)

            sources = inspect_resources(stage / 'wheels' / by_name[connector]['filename'], value['id'])
            if sources:
                check = isolated('-c', _CHECK_SOURCES, value['id'], input=json.dumps(sources),
                                 capture_output=True, text=True)
                if check.returncode or json.loads(check.stdout) != {'verified': len(sources)}:
                    raise ValueError('This core lacks the connector’s required Agentic instructions; '
                                     'update the core first')
            configured = _configuration(config)
            inputs = plain(instance / 'config/extension-inputs')
            inputs.mkdir(mode=0o700, exist_ok=True)
            if not _private(inputs.stat()):
                raise ValueError('Extension configuration directory must be private')
            config_path = plain(inputs / f'{expected}.json')
            adoption = plain(instance / 'config/extension-install.json')

            def admitted():
                return adoption.exists() and read_json(adoption).get('request', {}).get('bundle_sha256') == expected

            if not config_path.exists():
                launcher.save_json(config_path, configured)
            elif read_json(config_path) != configured:
                if admitted() or not resume:
                    raise ValueError('Resume requires the identical admitted extension configuration')
                # A rejected input may be corrected until the backend has recorded a request for it.
                launcher.save_json(config_path, configured)

            request = stage / 'dependency-check.json'
            launcher.save_json(request, {'wheels': wheels, 'before': journal['installed_before']})
            check = isolated('-c', _CHECK_ENVIRONMENT, request, capture_output=True, text=True)
            if check.returncode:
                record(phase='refused')
                raise ValueError(check.stderr.strip() or 'Offline dependency validation failed')
            record(installed_before=json.loads(check.stdout)['installed_before'], phase='installing-wheels')
            logged('pip.log', ('-m', 'pip', 'install', '--no-index', '--no-deps', '--no-compile', '--force-reinstall',
                               *staged), ('-m', 'pip', 'check'))
            record(phase='applying')
            # The additive installer takes the instance lock itself; the app lock stays held.
            instance_lock.close()
            instance_lock = None
            logged('adoption.log', ('-m', 'qorqut.bootstrap.extension_install', '--prepared-root', runtime,
                                    '--instance-root', instance, '--factory', value['factory'], '--bundle-sha256',
                                    expected, '--config', config_path,
                                    *(['--resume'] if resume and admitted() else [])))
            record(phase='complete')
            print('Extension installed. Start Qorqbot normally; account setup remains explicit.')
            return 0
        except BaseException:
            if journal is not None and journal.get('phase') in {'staged', 'refused'}:
                record(phase='refused')
            raise
        finally:
            if instance_lock is not None:
                instance_lock.close()


def main(argv=None, *, root=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('bundle', type=Path)
    parser.add_argument('--sha256', required=True)
    parser.add_argument('--config', type=Path)
    parser.add_argument('--resume', action='store_true')
    options = parser.parse_args(argv)
    return install(root or Path(__file__).resolve().parent.parent, options.bundle, options.sha256,
                   config=options.config, resume=options.resume)


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except (OSError, ValueError, SyntaxError, RuntimeError, subprocess.SubprocessError, tarfile.TarError,
            zipfile.BadZipFile) as error:
        print(f'Qorqbot extension install: {error}', file=sys.stderr)
        raise SystemExit(1)
