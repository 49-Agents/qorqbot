"""Carry an installation made before Google came under the extension contract over to it.

    python -I -B -m qorqut.bootstrap.google_carry_over --instance-root INSTANCE

The packaged launcher and the service's own start run this with the installation's own Python, only when the selection still
names the old Google connection or the retired Google Calendar extension. It prints only fixed lines when something could not
be carried, and it always exits 0: the start goes on whatever happened here.

Google came under the extension contract after it first shipped, so an installation made before that names its factory in
``config/extensions.json``. Nothing selects Google any more: the built-in folder is found at start. What an earlier set-up
saved stays exactly where it always was, in ``private/extensions/google/`` (the saved key, a pending connect, an unused
approval). ``carry_over`` writes the two small markers an older installation needs and only then takes the old entries out of
the selection; a marker that cannot be written leaves the entries where they are, and the next start tries again.

* ``calendar-only.json`` (exactly ``{"format": 1}``): the owner's ``config/calendar.json`` holds an own-client ``google`` entry and
  no valid key is saved, so the installation used Calendar alone. Google is ready for it, with no Gmail account and no Gmail tool.
* ``switch-on.json`` (exactly ``{"format": 1}``): the installation had the Google connection, so the agents that hold
  ``manage_gmail`` are switched on for Google by name once the start has recorded the extension (``apply_switches``). Google is
  on for the owner's Ordubashy by default; a registered global worker that held the capability keeps the Gmail tools this way.

The update step accepts the old factory for the same reason: an installation that has it must update, not be refused."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys

from qorqut_operations.contracts import DomainError
from qorqut_system import private_files
from qorqut_system.atomic import atomic_write
from qorqut_system.errors import LayerError

# The app defines none of these: they are copied from the extension (``extensions/google/code/qorqut_google``) and the launcher
# (``tools/distribution/native_launch.py``). The extension's own package is not importable here: the runtime carries Google's
# code as a folder, not as a wheel.
GOOGLE_FACTORY = 'qorqut_google.extension:create'
GOOGLE_CALENDAR_FACTORY = 'qorqut_google_calendar.extension:create'
GOOGLE_ID = 'google'
CALENDAR_ONLY_FILE = 'calendar-only.json'
SWITCH_FILE = 'switch-on.json'
CONNECTION_FILE = 'connection.json'
MARKER = {'format': 1}
GOOGLE_CARRY_FAILED = ("Google's old settings could not be fully carried over; what was left in place is tried again at "
                       "the next start.")
# The keys of a saved connection, as ``qorqut_google.store`` reads them.
CONNECTION_KEYS = ('email', 'client_id', 'client_secret', 'refresh_token', 'scopes', 'agent_id', 'connected_at')
MAX_CALENDAR_BYTES = 1024 * 1024


def _private_directories(folder):
    """Make ``folder`` and its parents below ``private/``, each a 0700 directory owned by this user; True when they are
    private.

    The same rules as the app's private files (``qorqut.private_files``): a symlink, another owner or any group or world
    access is refused, never quietly fixed, and a failure to make or read one is no failure of the start."""
    try:
        for directory in (folder.parents[1], folder.parent, folder):
            private_files.require_private_directory(directory, create=True)
    except (OSError, LayerError):
        return False
    return True


def _write_private(folder, name, data):
    """Replace ``folder/name`` with ``data``: a new 0600 temporary file, an atomic rename, the folder synced."""
    atomic_write(folder / name, data, mode=0o600)
    private_files.sync_folder(folder)


def _write_selection(config, selected, mode):
    """The bytes the launcher's ``save_json`` writes: two-space indent and a closing newline."""
    atomic_write(config, (json.dumps(selected, indent=2) + '\n').encode(), mode=mode)
    private_files.sync_folder(config.parent)


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _valid_connection(record):
    """Whether ``record`` is a saved key the extension would read (``qorqut_google.store``): every key, as text, and a list of
    scopes."""
    return (isinstance(record, dict) and set(record) == set(CONNECTION_KEYS)
            and all(_text(record[key]) for key in CONNECTION_KEYS if key != 'scopes')
            and isinstance(record['scopes'], list) and bool(record['scopes']) and all(_text(item) for item in record['scopes']))


def _read_json(path, max_bytes):
    """The parsed private file, or None when it is absent, not private, too large or not JSON."""
    try:
        return json.loads(private_files.read_private_file(path, max_bytes=max_bytes, directory_check=False))
    except (OSError, ValueError, LayerError):
        return None


def _has_key(folder):
    return _valid_connection(_read_json(folder / CONNECTION_FILE, 65536))


def _marker_ok(folder, name):
    """Whether ``name`` in the private folder is a private file holding exactly ``{"format": 1}``."""
    record = _read_json(folder / name, 4096)
    return isinstance(record, dict) and set(record) == {'format'} and type(record['format']) is int and record['format'] == 1


def _own_google_calendar(instance):
    """Whether the owner's calendar file holds an own-client ``google`` entry. A file that is not private or cannot be read
    counts as none: the host does not use it either."""
    record = _read_json(instance / 'config/calendar.json', MAX_CALENDAR_BYTES)
    connections = record.get('connections') if isinstance(record, dict) else None
    return isinstance(connections, dict) and any(isinstance(item, dict) and item.get('provider') == 'google'
                                                 for item in connections.values())


def carry_over(instance):
    """Carry one installation made before Google came under the extension contract over to it; True when it had something to
    carry.

    The markers an older installation needs are written first and read back; only then do the old entries leave the selection.
    The saved key, a pending connect and an unused approval are never touched. A step that cannot be done keeps the entries
    for the next start. Nothing here raises, and a failure is said in one fixed line that names no value. Nothing contacts
    Google: the status is what the extension's set-up reports at the next start."""
    try:
        return _carry_over(instance)
    except Exception:
        print(GOOGLE_CARRY_FAILED, file=sys.stderr)
        return False


def _carry_over(instance):
    instance = Path(instance)
    config = instance / 'config/extensions.json'
    try:
        if not config.is_file():
            return False
        selected = json.loads(config.read_text())
        entries = selected.get('extensions') if isinstance(selected, dict) else None
        if not isinstance(entries, list):
            raise ValueError('the selection is not readable')
    except (OSError, ValueError):
        print(GOOGLE_CARRY_FAILED, file=sys.stderr)
        return False
    factories = {item.get('factory') for item in entries if isinstance(item, dict)}
    old = factories & {GOOGLE_FACTORY, GOOGLE_CALENDAR_FACTORY}
    if not old:
        return False
    folder = instance / 'private' / 'extensions' / GOOGLE_ID
    failed = False
    wanted = []
    if _own_google_calendar(instance) and not _has_key(folder):
        wanted.append(CALENDAR_ONLY_FILE)
    if GOOGLE_FACTORY in old:
        wanted.append(SWITCH_FILE)
    for name in wanted:
        try:
            if _marker_ok(folder, name):
                continue                                  # a marker that is already there is kept as it is
            if not _private_directories(folder):
                failed = True
                continue
            _write_private(folder, name, json.dumps(MARKER, sort_keys=True).encode())
            if not _marker_ok(folder, name):
                failed = True
        except Exception:
            failed = True
    if not failed:
        try:
            mode = private_files.mode_of(os.lstat(config))
            selected['extensions'] = [item for item in entries
                                      if not (isinstance(item, dict) and item.get('factory') in old)]
            _write_selection(config, selected, mode)
        except Exception:
            failed = True
    if failed:
        print(GOOGLE_CARRY_FAILED, file=sys.stderr)
    return True


def apply_switches(instance, database, registry, *, extension=GOOGLE_ID, capability='manage_gmail'):
    """Switch ``extension`` on, by name, for every active agent whose profile holds ``capability`` (for Google, a registered
    global worker that had the Gmail tools keeps them): the agent ids switched. It runs at the start that recorded the
    extension, and only when ``switch-on.json`` is there; the marker is used up with the switches, and a switch that cannot be
    made keeps it for the next start. An agent whose role the manifest does not allow is skipped. Nothing here raises. The
    default is Google; Fastmail's carry-over calls this with its own name and capability."""
    folder = Path(instance) / 'private' / 'extensions' / extension
    marker = folder / SWITCH_FILE
    try:
        if not os.path.lexists(marker):
            return []
        switched = []
        with database.transaction() as uow:
            rows = uow.connection.execute('SELECT agent_id, profile_json FROM agent_profiles').fetchall()
            for row in rows:
                try:
                    profile = json.loads(row['profile_json'])
                except (TypeError, ValueError):
                    continue
                scope = profile.get('scope') if isinstance(profile, dict) else None
                holds = isinstance(scope, dict) and capability in (scope.get('global_capabilities') or ())
                if not holds or profile.get('status') != 'active':
                    continue
                try:
                    registry.switch(extension, row['agent_id'], True, uow=uow)
                except DomainError as problem:
                    if problem.code != 'forbidden':        # a role the extension is not for
                        raise
                    continue
                switched.append(row['agent_id'])
        private_files.remove_entry(folder, SWITCH_FILE)
        private_files.sync_folder(folder)
        return switched
    except Exception:
        return []


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Carry an installation made before Google came under the extension "
                                                 "contract over to it (starts nothing; always exits 0).")
    parser.add_argument('--instance-root', required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        carry_over(args.instance_root)
    except Exception:                             # the start goes on whatever happened here
        print(GOOGLE_CARRY_FAILED, file=sys.stderr)
    return 0


if __name__ == '__main__':
    sys.exit(main())
