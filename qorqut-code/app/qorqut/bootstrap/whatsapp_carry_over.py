"""Carry an installation made before WhatsApp came under the extension contract over to it.

    python -I -B -m qorqut.bootstrap.whatsapp_carry_over --instance-root INSTANCE

The packaged launcher and the service's own start run this with the installation's own Python, only when the selection still
names the old WhatsApp entry or one of the old files still exists. It prints only fixed lines when something could not be
carried or was left in place, and it always exits 0: the start goes on whatever happened here.

WhatsApp came under the extension contract after it first shipped, so an installation made before that names its factory in
config/extensions.json and keeps its files outside the extension's private folder. Nothing selects WhatsApp any more: the
built-in folder is found at start. ``carry_over`` moves the files into ``private/extensions/whatsapp/`` and reads each one
back before it retires the old one:

    config/whatsapp-personal.json           -> binding.json   (its managed-send secret path is rewritten to send.key)
    private/whatsapp-personal-send.key      -> send.key
    private/whatsapp-setup.json             -> linking.json
    private/whatsapp/                       -> data/          (the linked-device session, the message index, the rest)

A folder, a key and a marker are moved by one rename each, so they keep their modes and every one is either moved or not.
The account and agent the binding names, the messages and the receipts of a send already made stay valid, and a phone
that was linked stays linked. Sockets and locks are not moved: the helper makes them again at its start. The connector's
own lock is tried first, and while a helper still holds it no file is moved and the next start tries again. The selection
entry goes in every case, because the service cannot start while it is there; an old file that is left is enough to have
the next start try again. An older
``private/whatsapp-personal/`` folder is not touched. The update step accepts the old factory for the same reason: an
installation that has it must update, not be refused."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import sys
from uuid import UUID

from qorqut_system import locks, private_files
from qorqut_system.atomic import atomic_write
from qorqut_system.errors import LayerError

# The app defines none of these: they are copied from the extension (``extensions/whatsapp/code/qorqut_whatsapp``) and the
# launcher (``tools/distribution/native_launch.py``). The extension's own package is not importable here: the runtime
# carries WhatsApp's code as a folder, not as a wheel.
WHATSAPP_FACTORY = 'qorqut_whatsapp.extension:create'
WHATSAPP_ID = 'whatsapp'
HELPER = 'whatsapp-personal'
OLD_BINDING = 'config/whatsapp-personal.json'
OLD_KEY = 'private/whatsapp-personal-send.key'
OLD_MARKER = 'private/whatsapp-setup.json'
OLD_DATA = 'private/whatsapp'
BINDING, KEY, MARKER, DATA = 'binding.json', 'send.key', 'linking.json', 'data'
LOCK = 'reader.lock'
SESSION = 'session.sqlite3'
WHATSAPP_CARRY_FAILED = ("WhatsApp's old files could not be fully carried over; what was left in place is tried again at "
                         "the next start.")
WHATSAPP_CARRY_RUNNING = ("WhatsApp's connector is still running, so its old files were left in place; they are carried "
                          "over at the next start.")
WHATSAPP_CARRY_CONFLICT = ("WhatsApp already has files in its new folder that differ from the old ones; the new files are "
                           "kept and the old ones were left in place.")
HEX = re.compile(r'[0-9a-f]+')


def _private_directories(folder):
    """Make ``folder`` and its parents below ``private/``, each a 0700 directory owned by this user; True when they are
    private. The same rules as the app's private files: a symlink, another owner or any group or world access is refused,
    never quietly fixed, and a failure to make or read one is no failure of the start."""
    try:
        for directory in (folder.parents[1], folder.parent, folder):
            private_files.require_private_directory(directory, create=True)
    except (OSError, LayerError):
        return False
    return True


def _read(path, max_bytes):
    """The bytes of a private regular file (0600, this user, no symlink), or None when it is none of those."""
    try:
        return private_files.read_private_file(path, max_bytes=max_bytes, directory_check=False)
    except (OSError, LayerError):
        return None


def _hex(value, length):
    return isinstance(value, str) and len(value) == length and HEX.fullmatch(value) is not None


def _old_binding(instance, data):
    """The old binding as an object, when it is one the old extension would have accepted: version 1 or 2, the helper's
    own copy and sockets inside this installation, and for version 2 the managed-send transport at its fixed names."""
    try:
        value = json.loads(data)
        version = value['version']
        base = {'version', 'agent_id', 'binary', 'sha256', 'socket'}
        if version not in (1, 2) or set(value) != (base | {'managed_send'} if version == 2 else base):
            return None
        if str(UUID(value['agent_id'])) != value['agent_id'] or not _hex(value['sha256'], 64):
            return None
        binary = Path(value['binary'])
        copies = instance / 'runtime/connectors' / HELPER
        if binary.name != HELPER or binary.parent.parent != copies or not _hex(binary.parent.name, 40):
            return None
        if value['socket'] not in {str(instance / 'run/wa/read.sock'),
                                   str(Path('/run') / _runtime_name(instance) / 'read.sock')}:
            return None
        if version == 2:
            send = value['managed_send']
            if (set(send) != {'socket', 'secret_file', 'account_ref'} or not _hex(send['account_ref'], 64)
                    or send['secret_file'] != str(instance / OLD_KEY)
                    or send['socket'] not in {str(instance / 'run/wa/send.sock'),
                                              str(Path('/run') / _runtime_name(instance) / 'send.sock')}):
                return None
    except (ValueError, TypeError, KeyError):
        return None
    return value


def _runtime_name(instance):
    import hashlib
    return 'qorqut-wa-' + hashlib.sha256(str(instance).encode()).hexdigest()[:12]


def _new_binding(value, folder):
    """The binding as the extension reads it now: the same, with the managed-send secret at its new place."""
    moved = json.loads(json.dumps(value))
    if moved['version'] == 2:
        moved['managed_send']['secret_file'] = str(folder / KEY)
    return moved


def _held(data):
    """Whether a helper still holds the connector's lock in ``data``: it is then running, and nothing may be moved. No lock
    file means nothing runs."""
    try:
        with locks.lock(data, LOCK, exclusive=True, wait=False, create=False):
            return False
    except BlockingIOError:
        return True
    except (OSError, LayerError):
        return False


def _same(old, new, limit=4096):
    """Whether the two private files hold the same bytes."""
    left, right = _read(old, limit), _read(new, limit)
    return left is not None and left == right


def _remove(path):
    private_files.remove_entry(path.parent, path.name)
    private_files.sync_folder(path.parent)


def carry_over(instance):
    """Carry one installation made before WhatsApp came under the extension contract over to it; True when it had
    anything to carry.

    Each old file is moved into WhatsApp's private folder and read back before its old place is retired. A file that cannot
    be carried stays where it is for the next start; the selection entry goes all the same, or the service could not start.
    Files already in the new folder win over the old ones, which are then left in place. Nothing here raises, and failures
    and differences are said in fixed lines without a key. Nothing contacts WhatsApp: the status is what the extension's
    set-up reports at the next start."""
    try:
        return _carry_over(instance)
    except Exception:
        print(WHATSAPP_CARRY_FAILED, file=sys.stderr)
        return False


def _carry_over(instance):
    instance = Path(instance)
    config = instance / 'config/extensions.json'
    entries, selected, failed = [], None, False
    try:
        if config.is_file():
            selected = json.loads(config.read_text())
            entries = selected.get('extensions') if isinstance(selected, dict) else None
            if not isinstance(entries, list):
                raise ValueError('the selection is not readable')
    except (OSError, ValueError):
        entries, failed = [], True
    old = [item for item in entries if isinstance(item, dict) and item.get('factory') == WHATSAPP_FACTORY]
    sources = {name: instance / name for name in (OLD_BINDING, OLD_KEY, OLD_MARKER, OLD_DATA)}
    present = {name for name, path in sources.items() if os.path.lexists(path)}
    if not old and not present:
        if failed:
            print(WHATSAPP_CARRY_FAILED, file=sys.stderr)
        return False
    folder = instance / 'private' / 'extensions' / WHATSAPP_ID
    conflict = False
    running = OLD_DATA in present and _held(sources[OLD_DATA])
    if running:
        print(WHATSAPP_CARRY_RUNNING, file=sys.stderr)
    elif present and not _private_directories(folder):
        failed = True
    elif present:
        for name in (OLD_KEY, OLD_BINDING, OLD_MARKER, OLD_DATA):
            if name not in present:
                continue
            try:
                outcome = {OLD_KEY: _carry_key, OLD_BINDING: _carry_binding,
                           OLD_MARKER: _carry_marker, OLD_DATA: _carry_data}[name](instance, folder)
            except Exception:
                outcome = 'failed'
            failed = failed or outcome == 'failed'
            conflict = conflict or outcome == 'conflict'
    if old:
        try:
            mode = private_files.mode_of(os.lstat(config))
            selected['extensions'] = [item for item in entries
                                      if not (isinstance(item, dict) and item.get('factory') == WHATSAPP_FACTORY)]
            # The bytes the launcher's ``save_json`` writes: two-space indent and a closing newline.
            atomic_write(config, (json.dumps(selected, indent=2) + '\n').encode(), mode=mode)
            private_files.sync_folder(config.parent)
        except Exception:
            failed = True
    if conflict:
        print(WHATSAPP_CARRY_CONFLICT, file=sys.stderr)
    if failed:
        print(WHATSAPP_CARRY_FAILED, file=sys.stderr)
    return True


def _carry_key(instance, folder):
    """The managed-send secret: one rename, when it is a private regular file that holds a secret as long as the connector
    accepts (32 to 4096 bytes). 'failed' leaves it where it is; 'conflict' means the new place holds another one."""
    old, new = instance / OLD_KEY, folder / KEY
    secret = _read(old, 4097)
    if secret is None or not 32 <= len(secret.rstrip(b'\n')) <= 4096:
        return 'failed'
    if os.path.lexists(new):
        if _same(old, new):
            _remove(old)
            return 'done'
        return 'conflict'
    os.rename(old, new)
    private_files.sync_folder(folder)
    private_files.sync_folder(old.parent)
    return 'done' if _read(new, 4097) == secret else 'failed'


def _carry_binding(instance, folder):
    """The binding: written to ``binding.json`` with its secret path rewritten, read back, and only then removed from
    ``config/``. A binding the old extension would not have accepted stays where it is."""
    old, new = instance / OLD_BINDING, folder / BINDING
    data = _read(old, 65536)
    value = _old_binding(instance, data) if data is not None else None
    if value is None:
        return 'failed'
    moved = _new_binding(value, folder)
    text = (json.dumps(moved, indent=2) + '\n').encode()
    if os.path.lexists(new):
        kept = _read(new, 65536)
        if kept == text:
            _remove(old)
            return 'done'
        return 'conflict'
    atomic_write(new, text, mode=0o600)
    private_files.sync_folder(folder)
    if _read(new, 65536) != text:
        return 'failed'
    _remove(old)
    return 'done'


def _carry_marker(instance, folder):
    """The unfinished-setup marker, by one rename."""
    old, new = instance / OLD_MARKER, folder / MARKER
    if _read(old, 4096) is None:
        return 'failed'
    if os.path.lexists(new):
        if _same(old, new):
            _remove(old)
            return 'done'
        return 'conflict'
    os.rename(old, new)
    private_files.sync_folder(folder)
    private_files.sync_folder(old.parent)
    return 'done'


def _carry_data(instance, folder):
    """The helper's data folder, by one rename of the folder, so the session, the message index and the files beside them
    keep their modes and stay together. An empty folder already in the way is removed first; a folder that holds anything
    is kept, and the old one stays."""
    old, new = instance / OLD_DATA, folder / DATA
    try:
        private_files.require_private_directory(old)
    except (OSError, LayerError):
        return 'failed'
    linked = os.path.lexists(old / SESSION)
    if os.path.lexists(new):
        try:
            os.rmdir(new)
        except OSError:
            return 'conflict'
    os.rename(old, new)
    private_files.sync_folder(folder)
    private_files.sync_folder(old.parent)
    return 'done' if not linked or os.path.lexists(new / SESSION) else 'failed'


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Carry an installation made before WhatsApp came under the extension "
                                                 "contract over to it (starts nothing; always exits 0).")
    parser.add_argument('--instance-root', required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        carry_over(args.instance_root)
    except Exception:                             # the start goes on whatever happened here; no trace near a key
        print(WHATSAPP_CARRY_FAILED, file=sys.stderr)
    return 0


if __name__ == '__main__':
    sys.exit(main())
