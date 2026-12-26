from __future__ import annotations

import json
import os
from pathlib import Path
import re

from qorqut.bootstrap.carry_over_steps import (entries_of, listed, private_directories, private_folder, read_bytes,
                                               read_json, record_of, remove, retire, say, selection_writer, succeeds)
from qorqut.extension_setup import SETUP_FILE
from qorqut_system import private_files

KEY = re.compile(r'[A-Za-z0-9._~+/=:-]{16,2048}')
SETTINGS_FILE = 'settings.json'
CARRIED_OVER_FILE = 'carried-over.json'


def old_key(path):
    value = (read_bytes(path, directory_check=False) or b'').decode('ascii', 'replace').strip()
    return value if KEY.fullmatch(value) else None


def kept_key(folder):
    saved = record_of(read_json(folder / SETUP_FILE), ('key',))
    return saved and saved['key']


def carry_key(host, instance, factory, name, key_file, settings_of, failed_line, key_conflict, settings_conflict):
    """``host`` is the connector's module; its functions are looked up at each use, because outside code replaces them."""
    instance = Path(instance)
    key_path = instance / key_file
    found = listed(instance, failed_line)
    if not found:
        return False
    old = entries_of(found, factory)
    if not old and not os.path.lexists(key_path):
        return False
    folder = private_folder(instance, name)
    values = [value for value in map(settings_of, old) if value]
    settings = values[0] if values and all(value == values[0] for value in values) else None
    failed = False
    try:
        key = host._old_key(key_path)
    except Exception:
        key, failed = None, True

    def fill(file, value):  # a set-up file that is there is newer and stays
        if not os.path.lexists(folder / file):
            if not private_directories(folder):
                return False
            host._write_private(folder, file, json.dumps(value, sort_keys=True).encode())

    def keep_settings():
        saved = host._kept_settings(folder)
        if saved is None:
            return False
        if saved != settings:
            if not os.path.lexists(folder / CARRIED_OVER_FILE):
                if not private_directories(folder):
                    return False
                private_files.write_private_file(folder, CARRIED_OVER_FILE,
                                                 json.dumps(settings, sort_keys=True).encode())
            if host._kept_settings(folder, CARRIED_OVER_FILE) != settings:
                return False
            say(settings_conflict)

    def retire_key():
        saved = host._kept_key(folder)
        if not (key and saved):
            return False
        if saved == key:
            remove(key_path)
        else:
            say(key_conflict)  # deliberately not a failure

    if key:
        failed |= not succeeds(fill, SETUP_FILE, {'key': key})
    if settings:
        failed |= not succeeds(fill, SETTINGS_FILE, settings)
    done = not values or settings is not None and succeeds(keep_settings)
    failed |= not done
    if old and done:
        failed |= not succeeds(retire, selection_writer(host.atomic_write), found, factory)
    if os.path.lexists(key_path):
        failed |= not succeeds(retire_key)
    if failed:
        say(failed_line)
    return True
