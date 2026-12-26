from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys

from qorqut_system import locks, private_files
from qorqut_system.errors import LayerError

MARKER = {'format': 1}


def say(line):
    print(line, file=sys.stderr)


def guarded(carry, failed, *args):
    try:
        return carry(*args)
    except Exception:  # the service start goes on whatever happened, with no traceback that could hold a secret
        say(failed)
        return False


def succeeds(action, *args):
    """True unless ``action`` raised or returned False."""
    try:
        return action(*args) is not False
    except Exception:
        return False


def program(argv, connector, failed, run, *extra):
    parser = argparse.ArgumentParser(description=f"Carry an installation made before {connector} came under the extension "
                                                 "contract over to it (starts nothing; always exits 0).")
    parser.add_argument('--instance-root', required=True, type=Path)
    for flag, options in extra:
        parser.add_argument(flag, **options)
    guarded(run, failed, parser.parse_args(argv))
    return 0


def selection(instance):
    """(path, parsed file, entries) of the selection, None without the file; OSError or ValueError if unreadable."""
    config = instance / 'config/extensions.json'
    if not config.is_file():
        return None
    selected = json.loads(config.read_text())
    entries = selected.get('extensions') if isinstance(selected, dict) else None
    if not isinstance(entries, list):
        raise ValueError('the selection is not readable')
    return config, selected, entries


def listed(instance, failed=None):
    try:
        return selection(instance)
    except (OSError, ValueError):
        if failed:
            say(failed)
        return None


def entries_of(found, factory):
    return [item for item in found[2] if isinstance(item, dict) and item.get('factory') == factory] if found else []


def save(write, path, data, mode=0o600):
    """``write`` is the calling module's ``atomic_write``, which outside code may replace."""
    write(path, data, mode=mode)
    private_files.sync_folder(path.parent)


def selection_writer(write):
    # The bytes of the launcher's own selection writer.
    return lambda config, selected, mode: save(write, config, (json.dumps(selected, indent=2) + '\n').encode(), mode)


def retire(write, found, *factories):
    config, selected, entries = found
    mode = private_files.mode_of(os.lstat(config))
    selected['extensions'] = [item for item in entries
                              if not (isinstance(item, dict) and item.get('factory') in factories)]
    write(config, selected, mode)


def private_folder(instance, name):
    return instance / 'private' / 'extensions' / name


def is_private(folder, **create):
    try:
        private_files.require_private_directory(folder, **create)
    except (OSError, LayerError):
        return False
    return True


def private_directories(folder, depth=3):
    """Make ``private/``, ``private/extensions/`` and (depth 3) ``folder`` 0700; False when one is not private."""
    return all(is_private(path, create=True) for path in (folder.parents[1], folder.parent, folder)[:depth])


def read_bytes(path, max_bytes=4096, **checks):
    try:
        return private_files.read_private_file(path, max_bytes=max_bytes, **checks)
    except (OSError, LayerError):
        return None


def read_json(path, max_bytes=4096, **checks):
    try:
        return json.loads(private_files.read_private_file(path, max_bytes=max_bytes, **checks))
    except (OSError, ValueError, LayerError):
        return None


def record_of(value, keys):
    if (isinstance(value, dict) and set(value) == set(keys)
            and all(isinstance(value[key], str) and value[key] for key in keys)):
        return value
    return None


def marked(folder, name):
    record = read_json(folder / name, directory_check=False)
    return record == MARKER and type(record['format']) is int


def mark(write_private, folder, name):
    if marked(folder, name):
        return True
    if not private_directories(folder):
        return False
    write_private(folder, name, json.dumps(MARKER, sort_keys=True).encode())
    return marked(folder, name)


def remove(path):
    private_files.remove_entry(path.parent, path.name)
    private_files.sync_folder(path.parent)


def move(old, new):
    os.rename(old, new)
    private_files.sync_folder(new.parent)
    private_files.sync_folder(old.parent)


def vacated(path):
    """Removes an empty folder at ``path``; False when something else is in the way."""
    if os.path.lexists(path):
        try:
            os.rmdir(path)
        except OSError:
            return False
    return True


def held(folder, name):
    try:
        with locks.lock(folder, name, exclusive=True, wait=False, create=False):
            return False
    except BlockingIOError:
        return True
    except (OSError, LayerError):
        return False
