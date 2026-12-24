"""Back up and restore instance files around an offline update.

This module runs under the system Python and uses only its standard library and the system layer. It cannot use the
layer installed in ``runtime/venv``, which is being replaced, so it reads the layer's source tree that ships beside it
(``runtime/src``) or, in a checkout, at the repository root. Everything it needs from the layer is imported when this
module loads, before ``runtime/`` is moved.
"""
from __future__ import annotations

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
    """The layer's lock and private-file operations, imported from the source tree that ships beside this file."""
    here = Path(__file__).absolute().parent
    for source in (here / 'src/qorqut-system/src',  # runtime/update_carry.py beside runtime/src
                   here.parent.parent.parent / 'qorqut-system/src'):  # tools/distribution in a checkout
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
_fault_hook = lambda _phase: None
_RELOCK_SECONDS = 10


class RestoreFailed(RuntimeError):
    """The saved instance could not be put back safely."""


def _relative(value):
    if not isinstance(value, str) or not value or '\x00' in value:
        raise ValueError('Invalid backup path')
    path = PurePosixPath(value)
    if not path.parts or path.is_absolute() or str(path) != value or any(part in ('', '.', '..') for part in path.parts):
        raise ValueError('Invalid backup path')
    return path


def _paths(values):
    if not isinstance(values, list) or not values:
        raise ValueError('Invalid backup paths')
    parsed = [_relative(value) for value in values]
    if len(set(parsed)) != len(parsed):
        raise ValueError('Duplicate backup path')
    if any(a in b.parents for a in parsed for b in parsed if a != b):
        raise ValueError('Overlapping backup paths')
    if any(path.parts[0] == _MANIFEST for path in parsed):
        raise ValueError('Invalid backup path')
    excluded = (PurePosixPath('operations/.runtime/instance-lifetime.lock'),
                PurePosixPath('operations/.runtime/locks'))
    if any(path == lock or path in lock.parents or lock in path.parents for path in parsed for lock in excluded):
        raise ValueError('Update backups cannot include instance locks')
    return parsed


def _plain_directory(path):
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError('An update folder is not a plain folder')


def _safe_parent(base, relative):
    """Reject a link in existing parents without following it."""
    _plain_directory(base)
    path = base
    for part in relative.parts[:-1]:
        path = path / part
        try:
            _plain_directory(path)
        except FileNotFoundError:
            break


def _digest(path):
    digest = hashlib.sha256()
    with _open_read(path) as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _open_read(path):
    try:
        descriptor = private_files.open_read(path.parent, path.name)
    except PrivateFileError as exc:
        raise OSError(str(exc)) from exc
    if not stat.S_ISREG(os.fstat(descriptor).st_mode):
        os.close(descriptor)
        raise ValueError('A data file is not a plain file')
    return os.fdopen(descriptor, 'rb')


def _snapshot(instance, paths):
    entries = []

    def collect(relative):
        path = instance.joinpath(*relative.parts)
        try:
            info = path.lstat()
        except FileNotFoundError:
            entries.append({'path': str(relative), 'type': 'absent'})
            return
        mode = stat.S_IMODE(info.st_mode)
        if stat.S_ISLNK(info.st_mode):
            entries.append({'path': str(relative), 'type': 'link', 'target': private_files.read_link(path)})
        elif stat.S_ISDIR(info.st_mode):
            entries.append({'path': str(relative), 'type': 'directory', 'mode': mode})
            with os.scandir(path) as scan:
                names = sorted(entry.name for entry in scan)
            for name in names:
                collect(relative / name)
        elif stat.S_ISREG(info.st_mode):
            entries.append({'path': str(relative), 'type': 'file', 'mode': mode,
                            'size': info.st_size, 'sha256': _digest(path)})
        else:
            raise ValueError('A data file is not a plain file or folder')

    for relative in paths:
        _safe_parent(instance, relative)
        collect(relative)
    return entries


def _manifest_entries(manifest, paths):
    if (not isinstance(manifest, dict) or set(manifest) != {'format', 'paths', 'entries', 'complete'}
            or type(manifest['format']) is not int or manifest['format'] != 1
            or manifest['complete'] is not True or manifest['paths'] != [str(path) for path in paths]
            or not isinstance(manifest['entries'], list)):
        raise ValueError('The data backup record is invalid')
    entries = {}
    for entry in manifest['entries']:
        if not isinstance(entry, dict) or 'path' not in entry or 'type' not in entry:
            raise ValueError('The data backup record is invalid')
        relative = _relative(entry['path'])
        if relative in entries or not any(relative == path or path in relative.parents for path in paths):
            raise ValueError('The data backup record is invalid')
        kind = entry['type']
        keys = {'absent': {'path', 'type'}, 'directory': {'path', 'type', 'mode'},
                'link': {'path', 'type', 'target'}, 'file': {'path', 'type', 'mode', 'size', 'sha256'}}
        if not isinstance(kind, str) or kind not in keys or set(entry) != keys[kind]:
            raise ValueError('The data backup record is invalid')
        if kind in ('directory', 'file') and (type(entry['mode']) is not int or not 0 <= entry['mode'] <= 0o7777):
            raise ValueError('The data backup record is invalid')
        if kind == 'link' and (not isinstance(entry['target'], str) or '\x00' in entry['target']):
            raise ValueError('The data backup record is invalid')
        if kind == 'file' and (type(entry['size']) is not int or entry['size'] < 0
                               or not isinstance(entry['sha256'], str) or len(entry['sha256']) != 64
                               or any(c not in '0123456789abcdef' for c in entry['sha256'])):
            raise ValueError('The data backup record is invalid')
        entries[relative] = entry
    for path in paths:
        if path not in entries:
            raise ValueError('The data backup record is incomplete')
    for relative, entry in entries.items():
        if relative not in paths:
            parent = relative.parent
            if parent not in entries or entries[parent]['type'] != 'directory':
                raise ValueError('The data backup record is invalid')
        if entry['type'] == 'absent' and relative not in paths:
            raise ValueError('The data backup record is invalid')
    return entries


def _check_entry(path, entry):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return entry['type'] == 'absent'
    kind = entry['type']
    if kind == 'directory':
        return stat.S_ISDIR(info.st_mode) and stat.S_IMODE(info.st_mode) == entry['mode']
    if kind == 'link':
        return stat.S_ISLNK(info.st_mode) and private_files.read_link(path) == entry['target']
    if kind == 'file':
        return (stat.S_ISREG(info.st_mode) and stat.S_IMODE(info.st_mode) == entry['mode']
                and info.st_size == entry['size'] and _digest(path) == entry['sha256'])
    return False


def _check_tree(base, entries, *, backup=False):
    children = _children(entries)
    for relative, entry in entries.items():
        _safe_parent(base, relative)
        if not _check_entry(base.joinpath(*relative.parts), entry):
            raise ValueError('The data backup does not match its record' if backup else 'The data was not restored')
        if entry['type'] == 'directory':
            directory = base.joinpath(*relative.parts)
            with os.scandir(directory) as scan:
                found = {item.name for item in scan}
            expected = set(children.get(relative, {}))
            if found != expected:
                raise ValueError('The data backup does not match its record' if backup else 'The data was not restored')


def _children(entries):
    children = {}
    for relative in entries:
        children.setdefault(relative.parent, {})[relative.name] = relative
    return children


def _unique(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError('Duplicate backup record key')
        value[key] = item
    return value


def _backup(root, values):
    root = Path(root)
    instance = root / 'instance'
    requested = _paths(values)
    paths = []
    for relative in requested:
        _safe_parent(instance, relative)
        current = PurePosixPath()
        for part in relative.parts:
            current /= part
            try:
                instance.joinpath(*current.parts).lstat()
            except FileNotFoundError:
                break
        if any(current == path or path in current.parents for path in paths):
            continue
        paths = [path for path in paths if current not in path.parents]
        paths.append(current)
    paths = _paths([str(path) for path in paths])
    entries = _snapshot(instance, paths)
    size = sum(entry.get('size', 0) if entry['type'] != 'link' else len(os.fsencode(entry['target']))
               for entry in entries)
    needed = size * 2 + 512 * 1024 * 1024
    stage = root / '.update-staging'
    _plain_directory(root)
    _plain_directory(stage)
    free = shutil.disk_usage(stage).free
    if free < needed:
        gigabytes = max(1, (needed + 999_999_999) // 1_000_000_000)
        raise ValueError('There is not enough free disk space to back up your data. '
                         f'The update needs about {gigabytes} GB free.')
    backup = stage / 'carry-backup'
    backup.mkdir(mode=0o700)
    for entry in entries:
        relative = _relative(entry['path'])
        source, target = instance.joinpath(*relative.parts), backup.joinpath(*relative.parts)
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
    for entry in reversed(entries):
        if entry['type'] == 'directory':
            private_files.set_private(backup.joinpath(*_relative(entry['path']).parts), mode=entry['mode'])
    manifest = {'format': 1, 'paths': [str(path) for path in paths], 'entries': entries, 'complete': True}
    temporary = backup / '.BACKUP.json.tmp'
    with temporary.open('x', encoding='utf-8') as stream:
        private_files.set_private(temporary, mode=0o600)
        json.dump(manifest, stream, separators=(',', ':'))
        stream.write('\n')
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, backup / _MANIFEST)
    with (backup / _MANIFEST).open(encoding='utf-8') as stream:
        saved = json.load(stream, object_pairs_hook=_unique)
    checked = _manifest_entries(saved, paths)
    _check_tree(backup, checked, backup=True)
    return paths


def _remove(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if stat.S_ISDIR(info.st_mode):
        shutil.rmtree(path)
    else:
        path.unlink()


def _restore_entry(instance, backup, relative, entries, child_index):
    entry = entries[relative]
    destination = instance.joinpath(*relative.parts)
    source = backup.joinpath(*relative.parts)
    kind = entry['type']
    if kind == 'absent':
        _remove(destination)
    elif kind == 'directory':
        try:
            info = destination.lstat()
        except FileNotFoundError:
            info = None
        if info is not None and not stat.S_ISDIR(info.st_mode):
            _remove(destination)
            info = None
        if info is None:
            destination.mkdir(mode=0o700)
        private_files.set_private(destination, mode=entry['mode'] | stat.S_IRWXU)
        children = child_index.get(relative, {})
        with os.scandir(destination) as scan:
            actual = {item.name for item in scan}
        for name in sorted(actual - children.keys()):
            _remove(destination / name)
            _fault_hook('restore')
        for name in sorted(children):
            _restore_entry(instance, backup, children[name], entries, child_index)
        private_files.set_private(destination, mode=entry['mode'])
    elif kind == 'link':
        if not _check_entry(destination, entry):
            _remove(destination)
            private_files.make_link(entry['target'], destination)
    else:
        try:
            info = destination.lstat()
        except FileNotFoundError:
            info = None
        if info is not None and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1):
            _remove(destination)
            info = None
        if info is not None:
            private_files.set_private(destination, mode=entry['mode'] | stat.S_IWUSR)
        try:
            descriptor = private_files.open_entry(destination.parent, destination.name,
                                                  os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode=0o600)
        except PrivateFileError as exc:
            raise OSError(str(exc)) from exc
        try:
            with _open_read(source) as source_file, os.fdopen(descriptor, 'wb') as target_file:
                descriptor = None
                shutil.copyfileobj(source_file, target_file, 1024 * 1024)
                target_file.flush()
                private_files.set_private(target_file.fileno(), mode=entry['mode'])
                os.fsync(target_file.fileno())
        finally:
            if descriptor is not None:
                os.close(descriptor)
    _fault_hook('restore')


def restore(root, record):
    """Restore saved paths while the caller holds the instance lifetime lock."""
    root = Path(root)
    if not isinstance(record, dict) or not isinstance(record.get('carry'), dict):
        raise ValueError('The data backup record is invalid')
    carry = record['carry']
    if set(carry) != {'backup', 'paths'} or carry['backup'] != BACKUP:
        raise ValueError('The data backup record is invalid')
    paths = _paths(carry['paths'])
    _plain_directory(root)
    instance = root / 'instance'
    backup = root / '.update-staging' / 'carry-backup'
    _plain_directory(instance)
    _plain_directory(root / '.update-staging')
    _plain_directory(backup)
    manifest_path = backup / _MANIFEST
    if not stat.S_ISREG(manifest_path.lstat().st_mode):
        raise ValueError('The data backup record is invalid')
    with manifest_path.open(encoding='utf-8') as stream:
        manifest = json.load(stream, object_pairs_hook=_unique)
    entries = _manifest_entries(manifest, paths)
    _check_tree(backup, entries, backup=True)
    for relative in paths:
        _safe_parent(instance, relative)
    child_index = _children(entries)
    for relative in paths:
        _restore_entry(instance, backup, relative, entries, child_index)
    _check_tree(instance, entries)


def _command(root, command):
    runtime = root / 'runtime'
    return [str(runtime / 'venv/bin/python'), '-I', '-B', '-m', 'qorqut.bootstrap.native_update_carry',
            command, '--prepared-root', str(runtime), '--instance-root', str(root / 'instance')]


def _response(line):
    try:
        value = json.loads(line, object_pairs_hook=_unique)
    except (ValueError, TypeError) as exc:
        raise ValueError('The update did not answer correctly.') from exc
    if not isinstance(value, dict) or type(value.get('ok')) is not bool:
        raise ValueError('The update did not answer correctly.')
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
            os.ftruncate(descriptor, 0)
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
    response = _response(lines[-1] if lines else '')
    if process.returncode or not response['ok']:
        raise ValueError(_message(response))
    result = response.get('result')
    if not isinstance(result, dict) or type(result.get('needed')) is not bool:
        raise ValueError('The update did not answer correctly.')
    return result


def _apply(root, env, progress):
    current = None
    last = None
    steps = ('database', 'instructions', 'agents', 'verify')
    previous = -1
    with _open_log(root, 'carry-apply.log') as errors:
        process = subprocess.Popen(_command(root, 'apply'), cwd=root, env=env, stdout=subprocess.PIPE,
                                   stderr=errors, text=True, encoding='utf-8', errors='replace')
        try:
            for line in process.stdout:
                try:
                    value = json.loads(line, object_pairs_hook=_unique)
                except (ValueError, TypeError) as exc:
                    raise ValueError('The update did not answer correctly.') from exc
                if isinstance(value, dict) and set(value) == {'step'} and value['step'] in steps and last is None:
                    index = steps.index(value['step'])
                    if index != previous + 1:
                        raise ValueError('The update did not answer correctly.')
                    if current is not None:
                        progress(current, 'done')
                    current, previous = value['step'], index
                    progress(current, 'running')
                else:
                    if last is not None:
                        raise ValueError('The update did not answer correctly.')
                    last = _response(line)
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
    while True:
        try:
            locks.acquire(instance_lock, exclusive=True, wait=False)
            return
        except BlockingIOError:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RestoreFailed("Another program is using Qorqbot's data.") from None
            time.sleep(min(0.1, remaining))
        except OSError as exc:
            raise RestoreFailed("Another program is using Qorqbot's data.") from exc


def backup(root, env, record, save, progress):
    """Plan the update and save its instance paths before migration."""
    root = Path(root).absolute()
    wanted = _plan(root, env)
    progress('backup', 'running')
    try:
        paths = _backup(root, wanted.get('backup'))
    except Exception:
        progress('backup', 'failed')
        raise
    record['phase'] = 'backed-up'
    record['carry'] = {'backup': BACKUP, 'paths': [str(path) for path in paths]}
    save(record)
    progress('backup', 'done')


def run(root, env, record, save, progress, instance_lock):
    """Run the new runtime's offline update, keeping the saved instance for recovery."""
    root = Path(root).absolute()
    wanted = _plan(root, env)
    backed_up = record.get('phase') == 'backed-up'
    if not wanted['needed']:
        for step in (('database', 'instructions', 'agents') if backed_up
                     else ('backup', 'database', 'instructions', 'agents')):
            progress(step, 'skipped')
        return False
    if not backed_up:
        progress('backup', 'running')
        try:
            paths = _backup(root, wanted.get('backup'))
        except Exception:
            progress('backup', 'failed')
            raise
        record['carry'] = {'backup': BACKUP, 'paths': [str(path) for path in paths]}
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
    if backed_up:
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
        record['phase'] = 'carrying'
        record['carry'] = carry
        raise RestoreFailed('The saved data could not be restored.') from exc
    raise ValueError(str(failure)) from failure
