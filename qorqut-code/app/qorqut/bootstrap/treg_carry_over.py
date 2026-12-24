"""Carry an installation made before treg came under the extension contract over to it.

    python -I -B -m qorqut.bootstrap.treg_carry_over --instance-root INSTANCE

The packaged launcher runs this command with the installation's own Python, only when the selection still names the
old treg entry or ``config/treg-key`` still exists. It prints only fixed lines when something could not be carried or
values differ, and it always exits 0: the start goes on whatever happened here.

treg came under the extension contract after it first shipped, so an installation made before that names its factory
in config/extensions.json, keeps its key in config/treg-key and perhaps its own ceiling in the entry's config. Nothing
selects treg any more: the built-in folder is found at start. ``carry_over`` writes and checks the old key and ceiling
in treg's private folder before retiring their old sources. It leaves a source in place when it cannot be carried and
keeps newer set-up values. The update step accepts the old factory for the same reason: an installation that has it
must update, not be refused."""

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
CARRIED_OVER_FILE = 'carried-over.json'
TREG_CARRY_FAILED = ("treg's old settings could not be fully carried over; what was left in place is tried again at "
                     "the next start.")
TREG_CARRY_CONFLICT = ("treg's old key differs from the key it is set up with; the set-up key is kept and the old key "
                       "file was left in config/treg-key.")
TREG_CARRY_CEILING_CONFLICT = ("treg's old ceiling differs from the ceiling it is set up with; the set-up ceiling is "
                               "kept and the old one was saved in treg's private folder as carried-over.json.")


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
    """The readable set-up key in treg's private folder, or None.

    The folder and ``setup.json`` are private, and the file holds exactly ``{"key": <a non-empty string>}``, as the
    set-up reads it."""
    try:
        saved = json.loads(private_files.read_private_file(folder / SETUP_FILE, max_bytes=4096))
    except (OSError, ValueError, LayerError):
        return None
    if isinstance(saved, dict) and set(saved) == {'key'} and isinstance(saved['key'], str) and saved['key']:
        return saved['key']
    return None


def _old_treg_ceiling(entry):
    """The ceiling in an old entry's ``config``, when it holds one the old extension accepted."""
    config = entry.get('config') if isinstance(entry, dict) else None
    value = config.get('lookup_ceiling_usd') if isinstance(config, dict) else None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 < value <= MAX_TREG_CEILING_USD:
        return None
    return float(value)


def _kept_ceiling(folder, name=SETTINGS_FILE):
    """The readable ceiling in a private settings file, or None."""
    try:
        saved = json.loads(private_files.read_private_file(folder / name, max_bytes=4096))
    except (OSError, ValueError, LayerError):
        return None
    return _old_treg_ceiling({'config': saved})


def carry_over(instance):
    """Carry one installation made before treg came under the extension contract over to it; True when it changed it.

    The old key and any ceiling are written into treg's private folder, then read back before their sources are removed.
    Existing set-up files stay as they are. A different old key stays in ``config/treg-key``; a different old ceiling is
    saved in ``carried-over.json``. Old entries with different ceilings stay until their values can be reconciled. A
    source that cannot be carried stays in place for the next start. Nothing here raises, and failures and differences
    are said in fixed lines without the key. Nothing contacts treg: the status is what the extension's set-up reports
    at the next start."""
    try:
        return _carry_over(instance)
    except Exception:
        print(TREG_CARRY_FAILED, file=sys.stderr)
        return False


def _carry_over(instance):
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
    ceilings = {_old_treg_ceiling(item) for item in old}
    ceilings.discard(None)
    ceiling = next(iter(ceilings)) if len(ceilings) == 1 else None
    folder = instance / 'private' / 'extensions' / TREG_ID
    try:
        kept = _old_treg_key(key_path)
    except Exception:
        failed = True
    try:
        if kept and not os.path.lexists(folder / SETUP_FILE):
            if _private_directories(folder):
                _write_private(folder, SETUP_FILE, json.dumps({'key': kept}, sort_keys=True).encode())
            else:
                failed = True
    except Exception:
        failed = True
    try:
        if ceiling is not None and not os.path.lexists(folder / SETTINGS_FILE):
            if _private_directories(folder):
                saved = json.dumps({'lookup_ceiling_usd': ceiling}, sort_keys=True)
                _write_private(folder, SETTINGS_FILE, saved.encode())
            else:
                failed = True
    except Exception:
        failed = True

    ceiling_done = not ceilings
    if len(ceilings) > 1:
        failed = True
    elif ceiling is not None:
        try:
            saved_ceiling = _kept_ceiling(folder)
            if saved_ceiling is None:
                failed = True
            elif saved_ceiling == ceiling:
                ceiling_done = True
            else:
                if not os.path.lexists(folder / CARRIED_OVER_FILE):
                    if _private_directories(folder):
                        saved = json.dumps({'lookup_ceiling_usd': ceiling}, sort_keys=True)
                        private_files.write_private_file(folder, CARRIED_OVER_FILE, saved.encode())
                    else:
                        failed = True
                if _kept_ceiling(folder, CARRIED_OVER_FILE) == ceiling:
                    ceiling_done = True
                    print(TREG_CARRY_CEILING_CONFLICT, file=sys.stderr)
                else:
                    failed = True
        except Exception:
            failed = True

    if old and ceiling_done:
        try:
            mode = private_files.mode_of(os.lstat(config))
            selected['extensions'] = [item for item in entries
                                      if not (isinstance(item, dict) and item.get('factory') == TREG_FACTORY)]
            # The bytes the launcher's ``save_json`` writes: two-space indent and a closing newline.
            atomic_write(config, (json.dumps(selected, indent=2) + '\n').encode(), mode=mode)
            private_files.sync_folder(config.parent)
        except Exception:
            failed = True
    if os.path.lexists(key_path):
        try:
            saved_key = _kept_key(folder)
            if kept and saved_key == kept:
                private_files.remove_entry(key_path.parent, key_path.name)
                private_files.sync_folder(key_path.parent)
            elif kept and saved_key:
                # Kept on purpose: the set-up key wins and the old file stays for the owner, so nothing is retried.
                print(TREG_CARRY_CONFLICT, file=sys.stderr)
            else:
                failed = True
        except Exception:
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
