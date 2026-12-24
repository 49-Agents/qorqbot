"""Carry an installation made before Slack came under the extension contract over to it.

    python -I -B -m qorqut.bootstrap.slack_carry_over --instance-root INSTANCE

The packaged launcher and the service's own start run this with the installation's own Python, only when the selection still
names the old Slack entry or ``private/slack/connection.json`` still exists. It prints only fixed lines when something could
not be carried or values differ, and it always exits 0: the start goes on whatever happened here.

Slack came under the extension contract after it first shipped, so an installation made before that names its factory in
config/extensions.json and keeps its one connection record, with both tokens, in private/slack/connection.json. Nothing
selects Slack any more: the built-in folder is found at start. ``carry_over`` splits the record into Slack's private folder
(``setup.json`` holds the two tokens, ``connection.json`` the six keys that are not secret) and reads both back before it
retires the old record. It leaves the old record in place when it cannot be carried and keeps a newer set-up. The update step
accepts the old factory for the same reason: an installation that has it must update, not be refused."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys

from qorqut.extension_setup import SETUP_FILE
from qorqut_system import private_files
from qorqut_system.atomic import atomic_write
from qorqut_system.errors import LayerError

# The app defines none of these: they are copied from the extension (``extensions/slack/code/qorqut_slack``) and the launcher
# (``tools/distribution/native_launch.py``). The extension's own package is not importable here: the runtime carries Slack's
# code as a folder, not as a wheel.
SLACK_FACTORY = 'qorqut_slack.extension:create'
SLACK_ID = 'slack'
CONNECTION_FILE = 'connection.json'
IDENTITY = ('team_id', 'team_name', 'user_id', 'user_name', 'agent_id', 'connected_at')
SECRETS = ('app_token', 'user_token')
# What a record file may hold: the two tokens and the six keys beside them, a few hundred bytes.
MAX_BYTES = 4096
SLACK_CARRY_FAILED = ("Slack's old connection could not be fully carried over; what was left in place is tried again at the "
                      "next start.")
SLACK_CARRY_CONFLICT = ("Slack's old connection differs from the connection it is set up with; the set-up connection is kept "
                        "and the old record was left in private/slack/connection.json.")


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


def _record_shape(saved, keys):
    """``saved`` as a dict of exactly ``keys``, each a non-empty string, or None."""
    if isinstance(saved, dict) and set(saved) == set(keys) and all(isinstance(saved[key], str) and saved[key] for key in keys):
        return {key: saved[key] for key in keys}
    return None


def _read_json(path):
    return json.loads(private_files.read_private_file(path, max_bytes=MAX_BYTES))


def _old_record(path):
    """The record an earlier installation kept in ``private/slack/connection.json`` (all eight keys), or None.

    Only a private regular file (0600, this user, no symlink, in a private folder) holding exactly the eight keys, each a
    non-empty string, is read; a record that does not meet the rules was never usable by the old extension either, and is
    left exactly as it is."""
    try:
        return _record_shape(_read_json(path), (*IDENTITY, *SECRETS))
    except (OSError, ValueError, LayerError):
        return None


def _kept_tokens(folder):
    """The readable set-up in Slack's private folder: ``{'app_token', 'user_token'}``, or None. The folder and ``setup.json``
    are private, and the file holds exactly the two tokens, as the set-up reads it."""
    try:
        return _record_shape(_read_json(folder / SETUP_FILE), SECRETS)
    except (OSError, ValueError, LayerError):
        return None


def _kept_identity(folder):
    """The readable ``connection.json`` in Slack's private folder: the six keys that are not secret, or None."""
    try:
        return _record_shape(_read_json(folder / CONNECTION_FILE), IDENTITY)
    except (OSError, ValueError, LayerError):
        return None


def carry_over(instance):
    """Carry one installation made before Slack came under the extension contract over to it; True when it changed it.

    The old record is split into Slack's private folder and both files are read back before the old record is removed.
    Existing set-up files stay as they are; a set-up that differs from the old record is kept and the old record stays where
    it was, with one fixed line. A record that cannot be carried stays in place for the next start. Nothing here raises, and
    failures and differences are said in fixed lines without a token. Nothing contacts Slack: the status is what the
    extension's set-up reports at the next start."""
    try:
        return _carry_over(instance)
    except Exception:
        print(SLACK_CARRY_FAILED, file=sys.stderr)
        return False


def _carry_over(instance):
    instance = Path(instance)
    config = instance / 'config/extensions.json'
    old_path = instance / 'private/slack' / CONNECTION_FILE
    try:
        if not config.is_file():
            return False
        selected = json.loads(config.read_text())
        entries = selected.get('extensions') if isinstance(selected, dict) else None
        if not isinstance(entries, list):
            raise ValueError('the selection is not readable')
    except (OSError, ValueError):
        print(SLACK_CARRY_FAILED, file=sys.stderr)
        return False
    old = [item for item in entries if isinstance(item, dict) and item.get('factory') == SLACK_FACTORY]
    if not old and not os.path.lexists(old_path):
        return False
    failed = False
    conflict = False
    carried = False
    folder = instance / 'private' / 'extensions' / SLACK_ID
    record = None
    if os.path.lexists(old_path):
        try:
            record = _old_record(old_path)
        except Exception:
            record = None
        if record is None:
            failed = True
    if record is not None:
        tokens = {key: record[key] for key in SECRETS}
        identity = {key: record[key] for key in IDENTITY}
        try:
            kept_tokens, kept_identity = _kept_tokens(folder), _kept_identity(folder)
            exists = (os.path.lexists(folder / SETUP_FILE), os.path.lexists(folder / CONNECTION_FILE))
            # A file that is there but cannot be read is never replaced.
            if (exists[0] and kept_tokens is None) or (exists[1] and kept_identity is None):
                failed = True
            elif (kept_tokens not in (None, tokens)) or (kept_identity not in (None, identity)):
                conflict = True
            elif not _private_directories(folder):
                failed = True
            else:
                # The tokens first, so a connection file is never found beside tokens that are not its own.
                if kept_tokens is None:
                    _write_private(folder, SETUP_FILE, json.dumps(tokens, sort_keys=True).encode())
                if kept_identity is None:
                    _write_private(folder, CONNECTION_FILE, json.dumps(identity, sort_keys=True).encode())
                carried = _kept_tokens(folder) == tokens and _kept_identity(folder) == identity
                if not carried:
                    failed = True
        except Exception:
            failed = True

    # The entry goes once what it selected is carried, kept on purpose or there was nothing: a start that is told nothing
    # selects Slack no more, and the old record, when it stays, is carried again at the next start.
    if old:
        try:
            mode = private_files.mode_of(os.lstat(config))
            selected['extensions'] = [item for item in entries
                                      if not (isinstance(item, dict) and item.get('factory') == SLACK_FACTORY)]
            # The bytes the launcher's ``save_json`` writes: two-space indent and a closing newline.
            atomic_write(config, (json.dumps(selected, indent=2) + '\n').encode(), mode=mode)
            private_files.sync_folder(config.parent)
        except Exception:
            failed = True
    if carried and os.path.lexists(old_path):
        try:
            private_files.remove_entry(old_path.parent, old_path.name)
            private_files.sync_folder(old_path.parent)
            try:
                old_path.parent.rmdir()          # the old folder goes with its record, unless something else is in it
            except OSError:
                pass
        except Exception:
            failed = True
    if conflict:
        # Kept on purpose: the set-up connection wins and the old record stays for the owner, so nothing is retried.
        print(SLACK_CARRY_CONFLICT, file=sys.stderr)
    if failed:
        print(SLACK_CARRY_FAILED, file=sys.stderr)
    return True


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Carry an installation made before Slack came under the extension contract "
                                                 "over to it (starts nothing; always exits 0).")
    parser.add_argument('--instance-root', required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        carry_over(args.instance_root)
    except Exception:                             # the start goes on whatever happened here; no trace near a token
        print(SLACK_CARRY_FAILED, file=sys.stderr)
    return 0


if __name__ == '__main__':
    sys.exit(main())
