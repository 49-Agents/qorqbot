"""Carry an installation made before treg came under the extension contract over to it.

    python -I -B -m qorqut.bootstrap.treg_carry_over --instance-root INSTANCE

The packaged launcher runs this command with the installation's own Python, only when the selection still names the
old treg entry or ``config/treg-key`` still exists. It prints nothing but one fixed line when something could not be
carried, and it always exits 0: the start goes on whatever happened here.

treg came under the extension contract after it first shipped, so an installation made before that names its factory
in config/extensions.json, keeps its key in config/treg-key and perhaps its own ceiling in the entry's config. Nothing
selects treg any more: the built-in folder is found at start. ``carry_over`` moves the old key and ceiling into treg's
private folder once and removes the old entry and file. The update step accepts the old factory for the same
reason: an installation that has it must update, not be refused."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import sys

from qorqut.extension_setup import SETUP_FILE
from qorqut_system import private_files
from qorqut_system.atomic import atomic_write
from qorqut_system.errors import LayerError

# The app defines none of these: they are copied from the launcher (``tools/distribution/native_launch.py``). The
# extension's own package is not importable here: the runtime carries treg's code as a folder, not as a wheel.
TREG_FACTORY = 'qorqut_treg.extension:create'
TREG_ID = 'treg'
TREG_KEY = re.compile(r'[A-Za-z0-9._~+/=:-]{16,2048}')
MAX_TREG_CEILING_USD = 1.00
SETTINGS_FILE = 'settings.json'
TREG_CARRY_FAILED = ("treg's old settings could not be fully carried over; what was left in place is tried again at "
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


def _old_treg_key(path):
    """The key an earlier installation kept in ``config/treg-key``, or None.

    Only a private regular file (0600, this user, no symlink) is read; a key file that does not meet the rules was never
    usable by the old extension either, and is left exactly as it is."""
    try:
        data = private_files.read_private_file(path, max_bytes=4096, directory_check=False)
        value = data.decode('ascii').strip()
    except (OSError, LayerError, UnicodeDecodeError):
        return None
    return value if TREG_KEY.fullmatch(value) else None


def _kept_key(folder):
    """Whether treg's private folder holds a readable set-up key: the folder and ``setup.json`` are private, and the file
    holds exactly ``{"key": <a non-empty string>}``, as the set-up reads it."""
    try:
        saved = json.loads(private_files.read_private_file(folder / SETUP_FILE, max_bytes=4096))
    except (OSError, ValueError, LayerError):
        return False
    return isinstance(saved, dict) and set(saved) == {'key'} and isinstance(saved['key'], str) and bool(saved['key'])


def _old_treg_ceiling(entry):
    """The ceiling in an old entry's ``config``, when it holds one the old extension accepted."""
    config = entry.get('config') if isinstance(entry, dict) else None
    value = config.get('lookup_ceiling_usd') if isinstance(config, dict) else None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 < value <= MAX_TREG_CEILING_USD:
        return None
    return float(value)


def carry_over(instance):
    """Carry one installation made before treg came under the extension contract over to it; True when it changed it.

    Every entry that names the old factory leaves ``config/extensions.json``, in every case. The key the old extension
    kept in ``config/treg-key`` becomes the set-up's saved value (``setup.json`` in treg's private folder) and the entry's
    own ceiling becomes ``settings.json`` beside it. A set-up file that is already there is left alone, so a second run
    cannot lose a newer one. The old key file is removed only once ``setup.json`` holds a key; otherwise it stays exactly
    as it is, and the next start tries again. Nothing here raises: a folder that is not private, a selection that cannot
    be read and a write that fails stop what they can and say so in one fixed line. Nothing reads the key into a log, an
    error or a note, and nothing contacts treg: the status is what the extension's set-up reports at the next start."""
    instance = Path(instance)
    config = instance / 'config/extensions.json'
    key_path = instance / 'config/treg-key'
    try:
        if not config.is_file():
            return False
        selected = json.loads(config.read_text())
        entries = selected.get('extensions') if isinstance(selected, dict) else None
        if not isinstance(entries, list):
            raise ValueError('the selection is not readable')
    except (OSError, ValueError):
        print(TREG_CARRY_FAILED, file=sys.stderr)
        return False
    old = [item for item in entries if isinstance(item, dict) and item.get('factory') == TREG_FACTORY]
    if not old and not os.path.lexists(key_path):
        return False
    failed = False
    kept = None
    ceiling = _old_treg_ceiling(old[0]) if old else None
    folder = instance / 'private' / 'extensions' / TREG_ID
    try:
        kept = _old_treg_key(key_path)
        if kept and not os.path.lexists(folder / SETUP_FILE):
            if _private_directories(folder):
                _write_private(folder, SETUP_FILE, json.dumps({'key': kept}, sort_keys=True).encode())
            else:
                failed = True
        if ceiling is not None and not os.path.lexists(folder / SETTINGS_FILE):
            if _private_directories(folder):
                saved = json.dumps({'lookup_ceiling_usd': ceiling}, sort_keys=True)
                _write_private(folder, SETTINGS_FILE, saved.encode())
            else:
                failed = True
    except (OSError, ValueError, LayerError):
        failed = True
    if old:
        try:
            mode = private_files.mode_of(os.lstat(config))
            selected['extensions'] = [item for item in entries
                                      if not (isinstance(item, dict) and item.get('factory') == TREG_FACTORY)]
            # The bytes the launcher's ``save_json`` writes: two-space indent and a closing newline.
            atomic_write(config, (json.dumps(selected, indent=2) + '\n').encode(), mode=mode)
            private_files.sync_folder(config.parent)
        except (OSError, ValueError, LayerError):
            failed = True
    if os.path.lexists(key_path):
        try:
            if _kept_key(folder):
                private_files.remove_entry(key_path.parent, key_path.name)
                private_files.sync_folder(key_path.parent)
            else:
                failed = True                     # the old file stays exactly where it is, for the next start
        except (OSError, LayerError):
            failed = True
    if failed:
        print(TREG_CARRY_FAILED, file=sys.stderr)
    return True


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Carry an installation made before treg came under the extension "
                                                 "contract over to it (starts nothing; always exits 0).")
    parser.add_argument('--instance-root', required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        carry_over(args.instance_root)
    except Exception:                             # the start goes on whatever happened here; no trace near a key
        print(TREG_CARRY_FAILED, file=sys.stderr)
    return 0


if __name__ == '__main__':
    sys.exit(main())
