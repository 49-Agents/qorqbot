from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import sys
from uuid import UUID

from qorqut.bootstrap.carry_over_steps import (entries_of, guarded, held, is_private, move, private_directories,
                                               private_folder, program, read_bytes, remove, retire, save, say, selection,
                                               selection_writer, succeeds, vacated)
from qorqut_system.atomic import atomic_write

WHATSAPP_FACTORY = 'qorqut_whatsapp.extension:create'
HELPER = 'whatsapp-personal'
OLD_BINDING = 'config/whatsapp-personal.json'
OLD_KEY = 'private/whatsapp-personal-send.key'
OLD_MARKER = 'private/whatsapp-setup.json'
OLD_DATA = 'private/whatsapp'
BINDING, KEY, MARKER, DATA = 'binding.json', 'send.key', 'linking.json', 'data'
WHATSAPP_CARRY_FAILED = ("WhatsApp's old files could not be fully carried over; what was left in place is tried again at "
                         "the next start.")
WHATSAPP_CARRY_RUNNING = ("WhatsApp's connector is still running, so its old files were left in place; they are carried "
                          "over at the next start.")
WHATSAPP_CARRY_CONFLICT = ("WhatsApp already has files in its new folder that differ from the old ones; the new files are "
                           "kept and the old ones were left in place.")


def _read(path, max_bytes):
    return read_bytes(path, max_bytes, directory_check=False)


def _hex(value, length):
    return isinstance(value, str) and re.fullmatch('[0-9a-f]{%d}' % length, value) is not None


def _old_binding(instance, data):
    """The decoded binding if the old extension would have accepted it for this installation, else None."""
    try:
        value = json.loads(data)
        version = value['version']
        keys = {'version', 'agent_id', 'binary', 'sha256', 'socket'} | ({'managed_send'} if version == 2 else set())
        if version not in (1, 2) or set(value) != keys:
            return None
        if str(UUID(value['agent_id'])) != value['agent_id'] or not _hex(value['sha256'], 64):
            return None
        binary = Path(value['binary'])
        if (binary.name != HELPER or binary.parent.parent != instance / 'runtime/connectors' / HELPER
                or not _hex(binary.parent.name, 40)):
            return None
        runs = (instance / 'run/wa',
                Path('/run') / ('qorqut-wa-' + hashlib.sha256(str(instance).encode()).hexdigest()[:12]))
        if value['socket'] not in {str(run / 'read.sock') for run in runs}:
            return None
        if version == 2:
            send = value['managed_send']
            if (set(send) != {'socket', 'secret_file', 'account_ref'} or not _hex(send['account_ref'], 64)
                    or send['secret_file'] != str(instance / OLD_KEY)
                    or send['socket'] not in {str(run / 'send.sock') for run in runs}):
                return None
    except (ValueError, TypeError, KeyError):
        return None
    return value


# Each step answers True (carried), False (failed, left for the next start) or None (conflict, both kept).
def _settle(old, new, wanted, limit):
    if wanted is None or _read(new, limit) != wanted:
        return None
    remove(old)
    return True


def _carry_key(instance, folder):
    old, new = instance / OLD_KEY, folder / KEY
    secret = _read(old, 4097)
    if secret is None or not 32 <= len(secret.rstrip(b'\n')) <= 4096:  # connector's limits
        return False
    if os.path.lexists(new):
        return _settle(old, new, _read(old, 4096), 4096)
    move(old, new)
    return _read(new, 4097) == secret


def _carry_binding(instance, folder):
    old, new = instance / OLD_BINDING, folder / BINDING
    binding = _old_binding(instance, _read(old, 65536))
    if binding is None:
        return False
    if binding['version'] == 2:
        binding['managed_send']['secret_file'] = str(folder / KEY)
    text = (json.dumps(binding, indent=2) + '\n').encode()
    if os.path.lexists(new):
        return _settle(old, new, text, 65536)
    save(atomic_write, new, text)
    if _read(new, 65536) != text:
        return False
    remove(old)
    return True


def _carry_marker(instance, folder):
    old, new = instance / OLD_MARKER, folder / MARKER
    data = _read(old, 4096)
    if data is None:
        return False
    if os.path.lexists(new):
        return _settle(old, new, data, 4096)
    move(old, new)
    return True


def _carry_data(instance, folder):
    old, new = instance / OLD_DATA, folder / DATA
    if not is_private(old):
        return False
    linked = os.path.lexists(old / 'session.sqlite3')
    if not vacated(new):
        return None
    move(old, new)
    return not linked or os.path.lexists(new / 'session.sqlite3')


def _carry_over(instance):
    instance = Path(instance)
    found, failed = None, False
    try:
        found = selection(instance)
    except (OSError, ValueError):
        failed = True
    old = entries_of(found, WHATSAPP_FACTORY)
    steps = [(name, step) for name, step in ((OLD_KEY, _carry_key), (OLD_BINDING, _carry_binding),
                                             (OLD_MARKER, _carry_marker), (OLD_DATA, _carry_data))
             if os.path.lexists(instance / name)]
    if not old and not steps:
        if failed:
            say(WHATSAPP_CARRY_FAILED)
        return False
    folder = private_folder(instance, 'whatsapp')
    outcomes = set()
    if os.path.lexists(instance / OLD_DATA) and held(instance / OLD_DATA, 'reader.lock'):
        say(WHATSAPP_CARRY_RUNNING)
    elif steps and not private_directories(folder):
        failed = True
    else:
        for _, step in steps:
            try:
                outcomes.add(step(instance, folder))
            except Exception:
                outcomes.add(False)
    failed = failed or False in outcomes
    # The service cannot start while the old entry is there, so it goes in every case; an old file that is left is enough to
    # have the next start try again.
    if old and not succeeds(retire, selection_writer(atomic_write), found, WHATSAPP_FACTORY):
        failed = True
    if None in outcomes:
        say(WHATSAPP_CARRY_CONFLICT)
    if failed:
        say(WHATSAPP_CARRY_FAILED)
    return True


def carry_over(instance):
    return guarded(_carry_over, WHATSAPP_CARRY_FAILED, instance)


def main(argv=None) -> int:
    return program(argv, 'WhatsApp', WHATSAPP_CARRY_FAILED, lambda args: carry_over(args.instance_root))


if __name__ == '__main__':
    sys.exit(main())
