"""Back up, carry and restore instance data around an offline update, under the system Python.

The system layer is read from source beside this file and imported now, before runtime/ is moved.
"""
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import stat
import subprocess
import sys
import time


def _layer():
    here = Path(__file__).absolute().parent
    for source in (here / 'src/qorqut-system/src',  # runtime/update_carry.py
                   here.parent.parent.parent / 'qorqut-system/src'):  # a checkout
        if (source / 'qorqut_system/private_files.py').is_file():
            sys.path.insert(0, str(source))
            try:
                from qorqut_system import locks, private_files
                from qorqut_system.errors import PrivateFileError
            finally:
                sys.path.remove(str(source))
            return locks, private_files, PrivateFileError
    raise ImportError('The system layer source beside the update tool is missing')


locks, private_files, PrivateFileError = _layer()

BACKUP = '.update-staging/carry-backup'
_MANIFEST = 'BACKUP.json'
_RELOCK_SECONDS = 10
_INVALID = 'The data backup record is invalid'
_UNANSWERED = 'The update did not answer correctly.'
_APPLY_STEPS = ('database', 'instructions', 'agents', 'verify')


def _fault_hook(phase):
    pass


class RestoreFailed(RuntimeError):
    """The saved instance could not be put back safely."""


def _require(condition, message=_INVALID):
    if not condition:
        raise ValueError(message)


def _relative(value):
    message = 'Invalid backup path'
    _require(isinstance(value, str) and value and '\x00' not in value, message)
    path = PurePosixPath(value)
    _require(path.parts and not path.is_absolute() and str(path) == value
             and not any(part in ('', '.', '..') for part in path.parts), message)
    return path


def _paths(values):
    _require(isinstance(values, list) and values, 'Invalid backup paths')
    parsed = [_relative(value) for value in values]
    _require(len(set(parsed)) == len(parsed), 'Duplicate backup path')
    _require(not any(a in b.parents for a in parsed for b in parsed if a != b), 'Overlapping backup paths')
    _require(not any(path.parts[0] == _MANIFEST for path in parsed), 'Invalid backup path')
    excluded = (PurePosixPath('operations/.runtime/instance-lifetime.lock'),
                PurePosixPath('operations/.runtime/locks'))
    _require(not any(path == lock or path in lock.parents or lock in path.parents
                     for path in parsed for lock in excluded), 'Update backups cannot include instance locks')
    return parsed


def _lstat(path):
    try:
        return path.lstat()
    except FileNotFoundError:
        return None


def _plain_directory(path):
    _require(stat.S_ISDIR(path.lstat().st_mode), 'An update folder is not a plain folder')


def _safe_parent(base, relative):
    """Reject a link among the existing parents without following it."""
    _plain_directory(base)
    for part in relative.parts[:-1]:
        base = base / part
        try:
            _plain_directory(base)
        except FileNotFoundError:
            break


def _descriptor(opener, *args, **options):
    try:
        return opener(*args, **options)
    except PrivateFileError as exc:
        raise OSError(str(exc)) from exc


def _open_read(path):
    descriptor = _descriptor(private_files.open_read, path.parent, path.name)
    if not stat.S_ISREG(os.fstat(descriptor).st_mode):
        os.close(descriptor)
        raise ValueError('A data file is not a plain file')
    return os.fdopen(descriptor, 'rb')


def _digest(path):
    with _open_read(path) as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def _names(folder):
    with os.scandir(folder) as scan:
        return {item.name for item in scan}


def _snapshot(instance, paths):
    entries = []

    def collect(relative):
        path = instance / relative
        entry = {'path': str(relative), 'type': 'absent'}
        entries.append(entry)
        info = _lstat(path)
        if info is None:
            return
        mode = stat.S_IMODE(info.st_mode)
        if stat.S_ISLNK(info.st_mode):
            entry.update(type='link', target=private_files.read_link(path))
        elif stat.S_ISDIR(info.st_mode):
            entry.update(type='directory', mode=mode)
            for name in sorted(_names(path)):
                collect(relative / name)
        elif stat.S_ISREG(info.st_mode):
            entry.update(type='file', mode=mode, size=info.st_size, sha256=_digest(path))
        else:
            raise ValueError('A data file is not a plain file or folder')

    for relative in paths:
        _safe_parent(instance, relative)
        collect(relative)
    return entries


def _unique(pairs):
    value = {}
    for key, item in pairs:
        _require(key not in value, 'Duplicate backup record key')
        value[key] = item
    return value


def _read_manifest(path, paths):
    """{relative path: entry} of a fully validated BACKUP.json."""
    with path.open(encoding='utf-8') as stream:
        manifest = json.load(stream, object_pairs_hook=_unique)
    _require(isinstance(manifest, dict) and set(manifest) == {'format', 'paths', 'entries', 'complete'}
             and type(manifest['format']) is int and manifest['format'] == 1
             and manifest['complete'] is True and manifest['paths'] == [str(item) for item in paths]
             and isinstance(manifest['entries'], list))
    keys = {'absent': (), 'directory': ('mode',), 'link': ('target',), 'file': ('mode', 'size', 'sha256')}
    entries = {}
    for entry in manifest['entries']:
        _require(isinstance(entry, dict) and 'path' in entry and 'type' in entry)
        relative = _relative(entry['path'])
        _require(relative not in entries and any(relative == item or item in relative.parents for item in paths))
        kind = entry['type']
        _require(isinstance(kind, str) and kind in keys and set(entry) == {'path', 'type', *keys[kind]})
        if 'mode' in keys[kind]:
            _require(type(entry['mode']) is int and 0 <= entry['mode'] <= 0o7777)
        if kind == 'link':
            _require(isinstance(entry['target'], str) and '\x00' not in entry['target'])
        if kind == 'file':
            _require(type(entry['size']) is int and entry['size'] >= 0 and isinstance(entry['sha256'], str)
                     and len(entry['sha256']) == 64 and not set(entry['sha256']) - set('0123456789abcdef'))
        entries[relative] = entry
    _require(all(item in entries for item in paths), 'The data backup record is incomplete')
    for relative, entry in entries.items():
        if relative not in paths:
            parent = entries.get(relative.parent)
            _require(parent and parent['type'] == 'directory' and entry['type'] != 'absent')
    return entries


def _matches(path, entry):
    info = _lstat(path)
    kind = entry['type']
    if info is None:
        return kind == 'absent'
    if kind == 'directory':
        return stat.S_ISDIR(info.st_mode) and stat.S_IMODE(info.st_mode) == entry['mode']
    if kind == 'link':
        return stat.S_ISLNK(info.st_mode) and private_files.read_link(path) == entry['target']
    if kind == 'file':
        return (stat.S_ISREG(info.st_mode) and stat.S_IMODE(info.st_mode) == entry['mode']
                and info.st_size == entry['size'] and _digest(path) == entry['sha256'])
    return False


def _children(entries):
    children = {}
    for relative in entries:
        children.setdefault(relative.parent, {})[relative.name] = relative
    return children


def _check_tree(base, entries, message):
    children = _children(entries)
    for relative, entry in entries.items():
        _safe_parent(base, relative)
        path = base / relative
        _require(_matches(path, entry), message)
        if entry['type'] == 'directory':
            _require(_names(path) == set(children.get(relative, {})), message)


def _backup(root, values):
    """Save the instance paths into BACKUP and return them; a missing path is cut at its first missing part."""
    root = Path(root)
    instance = root / 'instance'
    paths = []
    for relative in _paths(values):
        _safe_parent(instance, relative)
        current = PurePosixPath()
        for part in relative.parts:
            current /= part
            if _lstat(instance / current) is None:
                break
        if not any(current == path or path in current.parents for path in paths):
            paths = [path for path in paths if current not in path.parents] + [current]
    paths = _paths([str(path) for path in paths])
    entries = _snapshot(instance, paths)
    size = sum(len(os.fsencode(entry['target'])) if entry['type'] == 'link' else entry.get('size', 0)
               for entry in entries)
    needed = size * 2 + 512 * 1024 * 1024
    stage = root / '.update-staging'
    _plain_directory(root)
    _plain_directory(stage)
    if shutil.disk_usage(stage).free < needed:
        gigabytes = max(1, (needed + 999_999_999) // 1_000_000_000)
        raise ValueError('There is not enough free disk space to back up your data. '
                         f'The update needs about {gigabytes} GB free.')
    backup = stage / 'carry-backup'
    backup.mkdir(mode=0o700)
    for entry in entries:
        source, target = instance / entry['path'], backup / entry['path']
        kind = entry['type']
        if kind == 'absent':
            continue
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if kind == 'directory':
            target.mkdir(mode=0o700, exist_ok=True)
        elif kind == 'link':
            private_files.make_link(entry['target'], target)
        else:
            with _open_read(source) as source_file, target.open('xb') as target_file:
                shutil.copyfileobj(source_file, target_file, 1024 * 1024)
                target_file.flush()
                os.fsync(target_file.fileno())
            private_files.set_private(target, mode=entry['mode'])
    for entry in reversed(entries):  # children first: a saved mode may forbid writing
        if entry['type'] == 'directory':
            private_files.set_private(backup / entry['path'], mode=entry['mode'])
    temporary = backup / '.BACKUP.json.tmp'
    with temporary.open('x', encoding='utf-8') as stream:
        private_files.set_private(temporary, mode=0o600)
        json.dump({'format': 1, 'paths': [str(path) for path in paths], 'entries': entries, 'complete': True},
                  stream, separators=(',', ':'))
        stream.write('\n')
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, backup / _MANIFEST)
    _check_tree(backup, _read_manifest(backup / _MANIFEST, paths), 'The data backup does not match its record')
    return paths


def _remove(path):
    info = _lstat(path)
    if info is None:
        return
    if stat.S_ISDIR(info.st_mode):
        shutil.rmtree(path)
    else:
        path.unlink()


def _restore_entry(instance, backup, relative, entries, children):
    entry = entries[relative]
    destination = instance / relative
    kind = entry['type']
    info = _lstat(destination)
    if kind == 'absent':
        _remove(destination)
    elif kind == 'directory':
        if info and not stat.S_ISDIR(info.st_mode):
            _remove(destination)
            info = None
        if info is None:
            destination.mkdir(mode=0o700)
        private_files.set_private(destination, mode=entry['mode'] | stat.S_IRWXU)
        below = children.get(relative, {})
        for name in sorted(_names(destination) - below.keys()):
            _remove(destination / name)
            _fault_hook('restore')
        for name in sorted(below):
            _restore_entry(instance, backup, below[name], entries, children)
        private_files.set_private(destination, mode=entry['mode'])
    elif kind == 'link':
        if not _matches(destination, entry):
            _remove(destination)
            private_files.make_link(entry['target'], destination)
    else:
        # A hard-linked file is replaced, not written through.
        if info and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1):
            _remove(destination)
        elif info:
            private_files.set_private(destination, mode=entry['mode'] | stat.S_IWUSR)
        descriptor = _descriptor(private_files.open_entry, destination.parent, destination.name,
                                 os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode=0o600)
        try:
            with _open_read(backup / relative) as source, os.fdopen(descriptor, 'wb') as target:
                descriptor = None
                shutil.copyfileobj(source, target, 1024 * 1024)
                target.flush()
                private_files.set_private(target.fileno(), mode=entry['mode'])
                os.fsync(target.fileno())
        finally:
            if descriptor is not None:
                os.close(descriptor)
    _fault_hook('restore')


def restore(root, record):
    """The caller holds the instance lifetime lock."""
    root = Path(root)
    _require(isinstance(record, dict) and isinstance(record.get('carry'), dict))
    carry = record['carry']
    _require(set(carry) == {'backup', 'paths'} and carry['backup'] == BACKUP)
    paths = _paths(carry['paths'])
    instance, backup = root / 'instance', root / BACKUP
    for folder in (root, instance, root / '.update-staging', backup):
        _plain_directory(folder)
    _require(stat.S_ISREG((backup / _MANIFEST).lstat().st_mode))
    entries = _read_manifest(backup / _MANIFEST, paths)
    _check_tree(backup, entries, 'The data backup does not match its record')
    for relative in paths:
        _safe_parent(instance, relative)
    children = _children(entries)
    for relative in paths:
        _restore_entry(instance, backup, relative, entries, children)
    _check_tree(instance, entries, 'The data was not restored')


def _command(root, command):
    runtime = root / 'runtime'
    return [str(runtime / 'venv/bin/python'), '-I', '-B', '-m', 'qorqut.bootstrap.native_update_carry',
            command, '--prepared-root', str(runtime), '--instance-root', str(root / 'instance')]


def _parse(line):
    try:
        return json.loads(line, object_pairs_hook=_unique)
    except (ValueError, TypeError) as exc:
        raise ValueError(_UNANSWERED) from exc


def _response(value):
    _require(isinstance(value, dict) and type(value.get('ok')) is bool, _UNANSWERED)
    return value


def _message(response):
    error = response.get('error')
    message = error.get('message') if isinstance(error, dict) else None
    return message if isinstance(message, str) and message else 'The update could not be completed.'


def _open_log(root, name):
    try:
        stage = root / '.update-staging'
        _plain_directory(root)
        _plain_directory(stage)
        descriptor = private_files.open_entry(stage, name, os.O_WRONLY | os.O_CREAT, mode=0o600)
        try:
            info = os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise OSError('unsafe log file')
            private_files.set_private(descriptor, mode=0o600)
            os.ftruncate(descriptor, 0)  # only after the checks
            return os.fdopen(descriptor, 'w', encoding='utf-8')
        except BaseException:
            os.close(descriptor)
            raise
    except (OSError, ValueError, PrivateFileError) as exc:
        raise ValueError('The update could not be completed.') from exc


def _plan(root, env):
    with _open_log(root, 'carry-plan.log') as errors:
        process = subprocess.run(_command(root, 'plan'), cwd=root, env=env, stdout=subprocess.PIPE,
                                 stderr=errors, text=True)
    lines = process.stdout.splitlines()
    response = _response(_parse(lines[-1] if lines else ''))
    if process.returncode or not response['ok']:
        raise ValueError(_message(response))
    result = response.get('result')
    _require(isinstance(result, dict) and type(result.get('needed')) is bool, _UNANSWERED)
    return result


def _apply(root, env, progress):
    """Follow the step lines, in order, up to the one final answer."""
    current = last = None
    seen = 0
    with _open_log(root, 'carry-apply.log') as errors:
        process = subprocess.Popen(_command(root, 'apply'), cwd=root, env=env, stdout=subprocess.PIPE,
                                   stderr=errors, text=True, encoding='utf-8', errors='replace')
        try:
            for line in process.stdout:
                value = _parse(line)
                if isinstance(value, dict) and set(value) == {'step'} and value['step'] in _APPLY_STEPS and last is None:
                    _require(_APPLY_STEPS.index(value['step']) == seen, _UNANSWERED)
                    if current is not None:
                        progress(current, 'done')
                    current, seen = value['step'], seen + 1
                    progress(current, 'running')
                else:
                    _require(last is None, _UNANSWERED)
                    last = _response(value)
            status = process.wait()
        except BaseException:
            if process.poll() is None:
                process.kill()
            process.wait()
            if current is not None:
                progress(current, 'failed')
            raise
        finally:
            process.stdout.close()
        if status != 0 or last is None or not last['ok']:
            if current is not None:
                progress(current, 'failed')
            raise ValueError(_message(last or {}))
        if current is not None and current != 'verify':
            progress(current, 'done')


def _relock(instance_lock):
    deadline = time.monotonic() + _RELOCK_SECONDS
    busy = "Another program is using Qorqbot's data."
    while True:
        try:
            locks.acquire(instance_lock, exclusive=True, wait=False)
            return
        except BlockingIOError:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RestoreFailed(busy) from None
            time.sleep(min(0.1, remaining))
        except OSError as exc:
            raise RestoreFailed(busy) from exc


def _save_data(root, wanted, record, progress):
    """Back up what the plan names into record['carry']; the 'backup' step is left running."""
    progress('backup', 'running')
    try:
        paths = _backup(root, wanted.get('backup'))
    except Exception:
        progress('backup', 'failed')
        raise
    record['carry'] = {'backup': BACKUP, 'paths': [str(path) for path in paths]}


def backup(root, env, record, save, progress):
    """Plan the update and save its instance paths before migration."""
    root = Path(root).absolute()
    _save_data(root, _plan(root, env), record, progress)
    record['phase'] = 'backed-up'
    save(record)
    progress('backup', 'done')


def run(root, env, record, save, progress, instance_lock):
    """Run the new runtime's offline update; False when none was needed."""
    root = Path(root).absolute()
    wanted = _plan(root, env)
    backed_up = record.get('phase') == 'backed-up'
    if not wanted['needed']:
        for step in ('backup', 'database', 'instructions', 'agents')[backed_up:]:
            progress(step, 'skipped')
        return False
    if not backed_up:
        _save_data(root, wanted, record, progress)
    record['phase'] = 'carrying'
    save(record)
    if not backed_up:
        progress('backup', 'done')
    failure = None
    locks.release(instance_lock)
    try:
        _apply(root, env, progress)
    except Exception as exc:
        failure = exc
    finally:
        _relock(instance_lock)
    if failure is None:
        return True
    if backed_up:  # the caller of an earlier backup() restores it
        raise ValueError(str(failure)) from failure
    try:
        restore(root, record)
    except Exception as exc:
        raise RestoreFailed('The saved data could not be restored.') from exc
    carry = record.pop('carry')
    record['phase'] = 'switched'
    try:
        save(record)
    except Exception as exc:
        record.update(phase='carrying', carry=carry)
        raise RestoreFailed('The saved data could not be restored.') from exc
    raise ValueError(str(failure)) from failure
