"""Carry an installation made before OpenRouter came under the extension contract over to it.

    python -I -B -m qorqut.bootstrap.openrouter_carry_over --instance-root INSTANCE

The packaged launcher and the service's own start run this with the installation's own Python, only when the selection still
names the old OpenRouter entry or ``config/openrouter-key`` still exists. It prints only fixed lines when something could not
be carried or values differ, and it always exits 0: the start goes on whatever happened here.

OpenRouter came under the extension contract after it first shipped, so an installation made before that names its factory
in config/extensions.json, keeps its key in config/openrouter-key and perhaps its own voice model and provider in the
entry's config. Nothing selects OpenRouter any more: the built-in folder is found at start. ``carry_over`` writes the old key
and the old settings into OpenRouter's private folder (``setup.json`` and ``settings.json``) and reads them back before it
retires their old sources. It leaves a source in place when it cannot be carried and keeps newer set-up values. The update
step accepts the old factory for the same reason: an installation that has it must update, not be refused."""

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

# The app defines none of these: they are copied from the extension (``extensions/openrouter/code/qorqut_openrouter``) and
# the launcher (``tools/distribution/native_launch.py``). The extension's own package is not importable here: the runtime
# carries OpenRouter's code as a folder, not as a wheel.
OPENROUTER_FACTORY = 'qorqut_openrouter.extension:create'
OPENROUTER_ID = 'openrouter'
OPENROUTER_KEY = re.compile(r'[A-Za-z0-9._~+/=:-]{16,2048}')
MODEL = re.compile(r'[a-z0-9][a-z0-9._-]{0,60}/[A-Za-z0-9][A-Za-z0-9._:-]{0,120}')
PROVIDER = re.compile(r'[a-z0-9][a-z0-9-]{0,60}(/[a-z0-9][a-z0-9.-]{0,40})?')
SETTINGS_KEYS = frozenset({'transcription_model', 'transcription_provider'})
SETTINGS_FILE = 'settings.json'
CARRIED_OVER_FILE = 'carried-over.json'
OPENROUTER_CARRY_FAILED = ("OpenRouter's old settings could not be fully carried over; what was left in place is tried "
                           "again at the next start.")
OPENROUTER_CARRY_CONFLICT = ("OpenRouter's old key differs from the key it is set up with; the set-up key is kept and the "
                             "old key file was left in config/openrouter-key.")
OPENROUTER_CARRY_SETTINGS_CONFLICT = ("OpenRouter's old voice settings differ from the settings it has now; the current "
                                      "settings are kept and the old ones were saved in OpenRouter's private folder as "
                                      "carried-over.json.")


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


def _old_key(path):
    """The key an earlier installation kept in ``config/openrouter-key``, or None.

    Only a private regular file (0600, this user, no symlink) is read; a key file that does not meet the rules was never
    usable by the old extension either, and is left exactly as it is."""
    try:
        data = private_files.read_private_file(path, max_bytes=4096, directory_check=False)
        value = data.decode('ascii').strip()
    except (OSError, LayerError, UnicodeDecodeError):
        return None
    return value if OPENROUTER_KEY.fullmatch(value) else None


def _kept_key(folder):
    """The readable set-up key in OpenRouter's private folder, or None.

    The folder and ``setup.json`` are private, and the file holds exactly ``{"key": <a non-empty string>}``, as the set-up
    reads it."""
    try:
        saved = json.loads(private_files.read_private_file(folder / SETUP_FILE, max_bytes=4096))
    except (OSError, ValueError, LayerError):
        return None
    if isinstance(saved, dict) and set(saved) == {'key'} and isinstance(saved['key'], str) and saved['key']:
        return saved['key']
    return None


def _old_settings(entry):
    """The voice settings in an old entry's ``config``: ``{name: value}`` for each of the two the old extension accepted.

    A provider set to nothing is a setting (it leaves the choice to OpenRouter), not an absence. A value the old extension
    would have refused is left out."""
    config = entry.get('config') if isinstance(entry, dict) else None
    if not isinstance(config, dict):
        return {}
    found = {}
    model = config.get('transcription_model')
    if isinstance(model, str) and MODEL.fullmatch(model):
        found['transcription_model'] = model
    provider = config.get('transcription_provider')
    if isinstance(provider, str) and (provider == '' or PROVIDER.fullmatch(provider)):
        found['transcription_provider'] = provider
    return found


def _kept_settings(folder, name=SETTINGS_FILE):
    """The readable settings in a private settings file of OpenRouter's private folder, or None.

    The file is private and holds only the two settings, each with a value the extension accepts. An empty object is
    readable: it holds no setting."""
    try:
        saved = json.loads(private_files.read_private_file(folder / name, max_bytes=4096))
    except (OSError, ValueError, LayerError):
        return None
    if not isinstance(saved, dict) or set(saved) - SETTINGS_KEYS:
        return None
    checked = _old_settings({'config': saved})
    return checked if checked == saved else None


def carry_over(instance):
    """Carry one installation made before OpenRouter came under the extension contract over to it; True when it changed it.

    The old key and any voice settings are written into OpenRouter's private folder, then read back before their sources are
    removed. Existing set-up files stay as they are. A different old key stays in ``config/openrouter-key``; different old
    settings are saved in ``carried-over.json``. Old entries with different settings stay until their values can be
    reconciled. A source that cannot be carried stays in place for the next start. Nothing here raises, and failures and
    differences are said in fixed lines without the key. Nothing contacts OpenRouter: the status is what the extension's
    set-up reports at the next start."""
    try:
        return _carry_over(instance)
    except Exception:
        print(OPENROUTER_CARRY_FAILED, file=sys.stderr)
        return False


def _carry_over(instance):
    instance = Path(instance)
    config = instance / 'config/extensions.json'
    key_path = instance / 'config/openrouter-key'
    try:
        if not config.is_file():
            return False
        selected = json.loads(config.read_text())
        entries = selected.get('extensions') if isinstance(selected, dict) else None
        if not isinstance(entries, list):
            raise ValueError('the selection is not readable')
    except (OSError, ValueError):
        print(OPENROUTER_CARRY_FAILED, file=sys.stderr)
        return False
    old = [item for item in entries if isinstance(item, dict) and item.get('factory') == OPENROUTER_FACTORY]
    if not old and not os.path.lexists(key_path):
        return False
    failed = False
    kept = None
    variants = {json.dumps(found, sort_keys=True) for found in map(_old_settings, old) if found}
    settings = json.loads(next(iter(variants))) if len(variants) == 1 else None
    folder = instance / 'private' / 'extensions' / OPENROUTER_ID
    try:
        kept = _old_key(key_path)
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
        if settings and not os.path.lexists(folder / SETTINGS_FILE):
            if _private_directories(folder):
                _write_private(folder, SETTINGS_FILE, json.dumps(settings, sort_keys=True).encode())
            else:
                failed = True
    except Exception:
        failed = True

    settings_done = not variants
    if len(variants) > 1:
        failed = True
    elif settings:
        try:
            saved_settings = _kept_settings(folder)
            if saved_settings is None:
                failed = True
            elif saved_settings == settings:
                settings_done = True
            else:
                if not os.path.lexists(folder / CARRIED_OVER_FILE):
                    if _private_directories(folder):
                        private_files.write_private_file(folder, CARRIED_OVER_FILE,
                                                         json.dumps(settings, sort_keys=True).encode())
                    else:
                        failed = True
                if _kept_settings(folder, CARRIED_OVER_FILE) == settings:
                    settings_done = True
                    print(OPENROUTER_CARRY_SETTINGS_CONFLICT, file=sys.stderr)
                else:
                    failed = True
        except Exception:
            failed = True

    if old and settings_done:
        try:
            mode = private_files.mode_of(os.lstat(config))
            selected['extensions'] = [item for item in entries
                                      if not (isinstance(item, dict) and item.get('factory') == OPENROUTER_FACTORY)]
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
                print(OPENROUTER_CARRY_CONFLICT, file=sys.stderr)
            else:
                failed = True
        except Exception:
            failed = True
    if failed:
        print(OPENROUTER_CARRY_FAILED, file=sys.stderr)
    return True


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Carry an installation made before OpenRouter came under the extension "
                                                 "contract over to it (starts nothing; always exits 0).")
    parser.add_argument('--instance-root', required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        carry_over(args.instance_root)
    except Exception:                             # the start goes on whatever happened here; no trace near a key
        print(OPENROUTER_CARRY_FAILED, file=sys.stderr)
    return 0


if __name__ == '__main__':
    sys.exit(main())
