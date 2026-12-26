from __future__ import annotations

import json
import os
from pathlib import Path
import sys

from qorqut.bootstrap.carry_over_steps import (entries_of, guarded, listed, mark, private_directories, private_folder,
                                               program, read_json, retire, save, say, selection_writer, succeeds)
from qorqut_system.atomic import atomic_write

FASTMAIL_FACTORY = 'qorqut_fastmail.extension:create'
FASTMAIL_ID = 'fastmail'
CAPABILITY = 'manage_fastmail'
SWITCH_FILE = 'switch-on.json'
# The old entry's own engine; only the extension's sender routes still read it.
ENGINE_FILE = 'external-engine.json'
ENGINE_KEYS = ('engine_url', 'admin_token_file')
FASTMAIL_CARRY_FAILED = ("Fastmail's old settings could not be fully carried over; what was left in place is tried again at "
                         "the next start.")


def _write_private(folder, name, data):
    save(atomic_write, folder / name, data)


def _old_engine(entries):
    for item in entries:
        config = item.get('config')
        if isinstance(config, dict) and all(isinstance(config.get(key), str) and config[key].strip()
                                            for key in ENGINE_KEYS):
            return {key: config[key] for key in ENGINE_KEYS}
    return None


def _kept_engine(folder):
    record = read_json(folder / ENGINE_FILE, directory_check=False)
    if (isinstance(record, dict) and set(record) == set(ENGINE_KEYS)
            and all(isinstance(value, str) for value in record.values())):
        return record
    return None


def _install(folder, engine):
    if not (private_directories(folder) and mark(_write_private, folder, SWITCH_FILE)):
        return False
    if engine is None:
        return True
    if os.path.lexists(folder / ENGINE_FILE):  # kept as it is; unreadable counts as not carried
        return _kept_engine(folder) is not None
    _write_private(folder, ENGINE_FILE, json.dumps(engine, sort_keys=True).encode())
    return _kept_engine(folder) == engine


def _carry_over(instance):
    instance = Path(instance)
    found = listed(instance, FASTMAIL_CARRY_FAILED)
    old = entries_of(found, FASTMAIL_FACTORY)
    if not old:
        return False
    if not (succeeds(_install, private_folder(instance, FASTMAIL_ID), _old_engine(old))
            and succeeds(retire, selection_writer(atomic_write), found, FASTMAIL_FACTORY)):
        say(FASTMAIL_CARRY_FAILED)
    return True


def carry_over(instance):
    return guarded(_carry_over, FASTMAIL_CARRY_FAILED, instance)


def apply_switches(instance, database, registry):
    from qorqut.bootstrap import google_carry_over
    return google_carry_over.apply_switches(instance, database, registry, extension=FASTMAIL_ID, capability=CAPABILITY)


def main(argv=None) -> int:
    return program(argv, 'Fastmail', FASTMAIL_CARRY_FAILED, lambda args: carry_over(args.instance_root))


if __name__ == '__main__':
    sys.exit(main())
