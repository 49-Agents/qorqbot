"""Carry an installation made before Fastmail came under the extension contract over to it.

    python -I -B -m qorqut.bootstrap.fastmail_carry_over --instance-root INSTANCE

The packaged launcher and the service's own start run this with the installation's own Python, only when the selection still
names the old Fastmail entry. It prints only fixed lines when something could not be carried, and it always exits 0: the start
goes on whatever happened here.

Fastmail came under the extension contract after it first shipped, so an installation made before that names its factory in
``config/extensions.json`` with the address of an email engine run on its own and the path of that engine's administration
token file. Nothing selects Fastmail any more: the built-in folder is found at start, and it talks to the built-in email engine.
There is nothing secret to carry over: the Fastmail API token only ever lived in the other engine's own environment, and the
token file the entry names belongs to that engine and is never read or touched here. Fastmail therefore starts ``not_set_up``,
and Ordubashy asks the owner for an API token. The address and the token file's path are not secrets, and Paper's managed
sender routes still need that engine (the built-in engine has no integration clients), so they are kept for that one use.

``carry_over`` writes the two small files the installation needs and only then takes the old entry out of the selection; a
file that cannot be written leaves the entry where it is, and the next start tries again.

* ``external-engine.json`` (exactly ``{"engine_url": ..., "admin_token_file": ...}``): the two keys of the old entry, copied and
  read back. Only the extension's ``route_client()`` reads it, for Paper's sender routes; Fastmail's mail tools always use the
  built-in engine. A file that is already there is kept as it is. An entry that holds neither key as text carries nothing.

* ``switch-on.json`` (exactly ``{"format": 1}``): the installation had Fastmail, so the agents that hold ``manage_fastmail`` are
  switched on for it by name once the start has recorded the extension (``apply_switches``). Fastmail is on for the owner's
  Ordubashy by default; a registered global worker, or an agent kept read-only by its own tool settings, that held the capability
  keeps its place this way. A switch made before the extension is ready takes effect when it is.

The update step accepts the old factory for the same reason: an installation that has it must update, not be refused."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys

from qorqut_system import private_files
from qorqut_system.atomic import atomic_write
from qorqut_system.errors import LayerError

# The app defines none of these: they are copied from the extension (``extensions/fastmail/code/qorqut_fastmail``) and the
# launcher (``tools/distribution/native_launch.py``). The extension's own package is not importable here: the runtime carries
# Fastmail's code as a folder, not as a wheel.
FASTMAIL_FACTORY = 'qorqut_fastmail.extension:create'
FASTMAIL_ID = 'fastmail'
CAPABILITY = 'manage_fastmail'
SWITCH_FILE = 'switch-on.json'
ENGINE_FILE = 'external-engine.json'
ENGINE_KEYS = ('engine_url', 'admin_token_file')
MARKER = {'format': 1}
FASTMAIL_CARRY_FAILED = ("Fastmail's old settings could not be fully carried over; what was left in place is tried again at "
                         "the next start.")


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


def _marker_ok(folder):
    """Whether ``switch-on.json`` in the private folder is a private file holding exactly ``{"format": 1}``."""
    try:
        record = json.loads(private_files.read_private_file(folder / SWITCH_FILE, max_bytes=4096, directory_check=False))
    except (OSError, ValueError, LayerError):
        return False
    return isinstance(record, dict) and set(record) == {'format'} and type(record['format']) is int and record['format'] == 1


def _old_engine(entries):
    """``{"engine_url", "admin_token_file"}`` of the first old entry that holds both as non-empty text, or None."""
    for item in entries:
        config = item.get('config') if isinstance(item, dict) and item.get('factory') == FASTMAIL_FACTORY else None
        if isinstance(config, dict) and all(isinstance(config.get(key), str) and config[key].strip() for key in ENGINE_KEYS):
            return {key: config[key] for key in ENGINE_KEYS}
    return None


def _kept_engine(folder):
    """The readable ``external-engine.json`` of Fastmail's private folder (exactly the two keys, each text), or None."""
    try:
        record = json.loads(private_files.read_private_file(folder / ENGINE_FILE, max_bytes=4096, directory_check=False))
    except (OSError, ValueError, LayerError):
        return None
    return record if isinstance(record, dict) and set(record) == set(ENGINE_KEYS) and all(isinstance(record[key], str) for key in ENGINE_KEYS) else None


def _carry_engine(folder, wanted):
    """Put the old entry's engine into ``external-engine.json`` and read it back; True when it is there. A file already there
    is kept as it is, one that cannot be read is never replaced (and counts as not carried)."""
    if os.path.lexists(folder / ENGINE_FILE):
        return _kept_engine(folder) is not None
    _write_private(folder, ENGINE_FILE, json.dumps(wanted, sort_keys=True).encode())
    return _kept_engine(folder) == wanted


def carry_over(instance):
    """Carry one installation made before Fastmail came under the extension contract over to it; True when it had something
    to carry.

    The marker is written first and read back; only then does the old entry leave the selection. Nothing else is touched:
    not the token file the entry names, not the owner's calendar file. A step that cannot be done keeps the entry for the next
    start. Nothing here raises, and a failure is said in one fixed line that names no value. Nothing contacts Fastmail: the
    status is what the extension's set-up reports at the next start."""
    try:
        return _carry_over(instance)
    except Exception:
        print(FASTMAIL_CARRY_FAILED, file=sys.stderr)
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
        print(FASTMAIL_CARRY_FAILED, file=sys.stderr)
        return False
    if not any(isinstance(item, dict) and item.get('factory') == FASTMAIL_FACTORY for item in entries):
        return False
    folder = instance / 'private' / 'extensions' / FASTMAIL_ID
    engine = _old_engine(entries)
    failed = False
    try:
        if not _private_directories(folder):
            failed = True
        else:
            if not _marker_ok(folder):                    # a marker that is already there is kept as it is
                _write_private(folder, SWITCH_FILE, json.dumps(MARKER, sort_keys=True).encode())
                failed = not _marker_ok(folder)
            if engine is not None and not failed:
                failed = not _carry_engine(folder, engine)
    except Exception:
        failed = True
    if not failed:
        try:
            mode = private_files.mode_of(os.lstat(config))
            selected['extensions'] = [item for item in entries
                                      if not (isinstance(item, dict) and item.get('factory') == FASTMAIL_FACTORY)]
            _write_selection(config, selected, mode)
        except Exception:
            failed = True
    if failed:
        print(FASTMAIL_CARRY_FAILED, file=sys.stderr)
    return True


def apply_switches(instance, database, registry):
    """Switch Fastmail on, by name, for every active agent whose profile holds ``manage_fastmail``: the agent ids switched.
    It runs at the start that recorded the extension, and only when ``switch-on.json`` is there; the marker is used up with the
    switches, and a switch that cannot be made keeps it for the next start. It is the same step as Google's, for Fastmail's
    name and capability. Nothing here raises."""
    from qorqut.bootstrap import google_carry_over
    return google_carry_over.apply_switches(instance, database, registry, extension=FASTMAIL_ID, capability=CAPABILITY)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Carry an installation made before Fastmail came under the extension "
                                                 "contract over to it (starts nothing; always exits 0).")
    parser.add_argument('--instance-root', required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        carry_over(args.instance_root)
    except Exception:                             # the start goes on whatever happened here
        print(FASTMAIL_CARRY_FAILED, file=sys.stderr)
    return 0


if __name__ == '__main__':
    sys.exit(main())
