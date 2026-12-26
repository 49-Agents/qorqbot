from __future__ import annotations

import json
import os
from pathlib import Path
import sys

from qorqut.bootstrap.carry_over_steps import (entries_of, guarded, listed, private_directories, private_folder, program,
                                               read_json, record_of, remove, retire, save, say, selection_writer,
                                               succeeds)
from qorqut.extension_setup import SETUP_FILE
from qorqut_system import private_files
from qorqut_system.atomic import atomic_write

SLACK_FACTORY = 'qorqut_slack.extension:create'
CONNECTION_FILE = 'connection.json'
IDENTITY = ('team_id', 'team_name', 'user_id', 'user_name', 'agent_id', 'connected_at')
SECRETS = ('app_token', 'user_token')
SLACK_CARRY_FAILED = ("Slack's old connection could not be fully carried over; what was left in place is tried again at the "
                      "next start.")
SLACK_CARRY_CONFLICT = ("Slack's old connection differs from the connection it is set up with; the set-up connection is kept "
                        "and the old record was left in private/slack/connection.json.")


def _write_private(folder, name, data):
    save(atomic_write, folder / name, data)


def _old_record(path):
    return record_of(read_json(path), IDENTITY + SECRETS)


def _kept_tokens(folder):
    return record_of(read_json(folder / SETUP_FILE), SECRETS)


def _kept_identity(folder):
    return record_of(read_json(folder / CONNECTION_FILE), IDENTITY)


def _split(old_path, folder):
    """'done', 'conflict' (another set-up is there) or 'failed'."""
    record = _old_record(old_path)
    if record is None:
        return 'failed'
    # list order is write order: setup.json must exist before connection.json does
    parts = [(SETUP_FILE, _kept_tokens, {key: record[key] for key in SECRETS}),
             (CONNECTION_FILE, _kept_identity, {key: record[key] for key in IDENTITY})]
    there = [read(folder) for _, read, _ in parts]
    if any(old is None and os.path.lexists(folder / name) for (name, _, _), old in zip(parts, there)):
        return 'failed'  # there but unreadable
    if any(old not in (None, value) for (_, _, value), old in zip(parts, there)):
        return 'conflict'
    if not private_directories(folder):
        return 'failed'
    for (name, _, value), old in zip(parts, there):
        if old is None:
            _write_private(folder, name, json.dumps(value, sort_keys=True).encode())
    return 'done' if all(read(folder) == value for _, read, value in parts) else 'failed'


def _drop_record(path):
    remove(path)
    try:
        path.parent.rmdir()
    except OSError:
        pass  # the old folder stays while something else is in it


def _carry_over(instance):
    instance = Path(instance)
    old_path = instance / 'private/slack' / CONNECTION_FILE
    found = listed(instance, SLACK_CARRY_FAILED)
    if not found:
        return False
    old = entries_of(found, SLACK_FACTORY)
    if not old and not os.path.lexists(old_path):
        return False
    outcome = None
    if os.path.lexists(old_path):
        try:
            outcome = _split(old_path, private_folder(instance, 'slack'))
        except Exception:
            outcome = 'failed'
    failed = outcome == 'failed'
    # dropped even after a failure; a leftover record alone triggers the retry
    if old:
        failed |= not succeeds(retire, selection_writer(atomic_write), found, SLACK_FACTORY)
    if outcome == 'done' and os.path.lexists(old_path):
        failed |= not succeeds(_drop_record, old_path)
    if outcome == 'conflict':
        say(SLACK_CARRY_CONFLICT)
    if failed:
        say(SLACK_CARRY_FAILED)
    return True


def carry_over(instance):
    return guarded(_carry_over, SLACK_CARRY_FAILED, instance)


def main(argv=None) -> int:
    return program(argv, 'Slack', SLACK_CARRY_FAILED, lambda args: carry_over(args.instance_root))


if __name__ == '__main__':
    sys.exit(main())
