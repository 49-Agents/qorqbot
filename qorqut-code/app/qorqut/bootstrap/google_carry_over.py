from __future__ import annotations

import json
import os
from pathlib import Path
import sys

from qorqut.bootstrap.carry_over_steps import (guarded, listed, mark, private_folder, program, read_json, remove, retire,
                                               save, say, selection_writer, succeeds)
from qorqut_operations.contracts import DomainError
from qorqut_system.atomic import atomic_write

GOOGLE_FACTORY = 'qorqut_google.extension:create'
GOOGLE_CALENDAR_FACTORY = 'qorqut_google_calendar.extension:create'
GOOGLE_ID = 'google'
CALENDAR_ONLY_FILE = 'calendar-only.json'
SWITCH_FILE = 'switch-on.json'
GOOGLE_CARRY_FAILED = ("Google's old settings could not be fully carried over; what was left in place is tried again at "
                       "the next start.")
CONNECTION_KEYS = ('email', 'client_id', 'client_secret', 'refresh_token', 'scopes', 'agent_id', 'connected_at')


def _write_private(folder, name, data):
    save(atomic_write, folder / name, data)


def _write_selection(config, selected, mode):
    selection_writer(atomic_write)(config, selected, mode)


def _has_key(folder):
    record = read_json(folder / 'connection.json', 65536, directory_check=False)
    if not isinstance(record, dict) or set(record) != set(CONNECTION_KEYS):
        return False
    scopes = record['scopes']
    texts = [record[key] for key in CONNECTION_KEYS if key != 'scopes']
    return (isinstance(scopes, list) and bool(scopes)
            and all(isinstance(value, str) and value.strip() for value in texts + scopes))


def _own_google_calendar(instance):
    record = read_json(instance / 'config/calendar.json', 1024 * 1024, directory_check=False)
    connections = record.get('connections') if isinstance(record, dict) else None
    return isinstance(connections, dict) and any(isinstance(item, dict) and item.get('provider') == 'google'
                                                 for item in connections.values())


def _carry_over(instance):
    instance = Path(instance)
    found = listed(instance, GOOGLE_CARRY_FAILED)
    if not found:
        return False
    old = ({item.get('factory') for item in found[2] if isinstance(item, dict)}
           & {GOOGLE_FACTORY, GOOGLE_CALENDAR_FACTORY})
    if not old:
        return False
    folder = private_folder(instance, GOOGLE_ID)
    markers = []
    if _own_google_calendar(instance) and not _has_key(folder):
        markers.append(CALENDAR_ONLY_FILE)
    if GOOGLE_FACTORY in old:
        markers.append(SWITCH_FILE)
    # Every marker is tried; the entries leave the selection only when all of them are there.
    written = [succeeds(mark, _write_private, folder, name) for name in markers]
    if not (all(written) and succeeds(retire, _write_selection, found, *old)):
        say(GOOGLE_CARRY_FAILED)
    return True


def carry_over(instance):
    return guarded(_carry_over, GOOGLE_CARRY_FAILED, instance)


def apply_switches(instance, database, registry, *, extension=GOOGLE_ID, capability='manage_gmail'):
    """Returns the agent ids switched; raises nothing, and a failure keeps ``switch-on.json`` for the next start."""
    folder = private_folder(Path(instance), extension)
    try:
        if not os.path.lexists(folder / SWITCH_FILE):
            return []
        switched = []
        with database.transaction() as uow:
            for row in uow.connection.execute('SELECT agent_id, profile_json FROM agent_profiles').fetchall():
                try:
                    profile = json.loads(row['profile_json'])
                except (TypeError, ValueError):
                    continue
                scope = profile.get('scope') if isinstance(profile, dict) else None
                if (not isinstance(scope, dict) or capability not in (scope.get('global_capabilities') or ())
                        or profile.get('status') != 'active'):
                    continue
                try:
                    registry.switch(extension, row['agent_id'], True, uow=uow)
                except DomainError as problem:
                    if problem.code != 'forbidden':  # forbidden: this role may not have it
                        raise
                else:
                    switched.append(row['agent_id'])
        remove(folder / SWITCH_FILE)
        return switched
    except Exception:
        return []


def main(argv=None) -> int:
    return program(argv, 'Google', GOOGLE_CARRY_FAILED, lambda args: carry_over(args.instance_root))


if __name__ == '__main__':
    sys.exit(main())
