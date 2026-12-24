"""Carry an installation made before the email engine came under the extension contract over to it.

    python -I -B -m qorqut.bootstrap.mail_carry_over --instance-root INSTANCE

The packaged launcher and the service's own start run this with the installation's own Python, only when the engine's old private
folder ``private/mail-engine/`` still exists. It prints only fixed lines when something could not be carried, and it always exits
0: the start goes on whatever happened here.

The email engine never had a selection entry: the service always ran it as a child. It is the built-in extension ``mail`` now,
whose private files are in ``private/extensions/mail/``, and an installation made before that kept them in
``private/mail-engine/``: the engine's database with its write-ahead files and its lock, the endpoint file of a running engine
and ``arrival-cursors.json``, the cursors of the note writer. ``carry_over`` moves that folder by one rename, so every name, mode
and byte inside is kept and the move is whole or not done. The cursors therefore survive: mail that arrived after the last
note is noted once, and none is noted twice.

It moves nothing while an engine still holds the database's lock (a child that a killed service left behind): the folder stays
where it is and the next start tries again. An empty folder already in the new place is replaced; a folder that holds anything
there is never replaced, and the old folder is then left in place. A folder that is a link, or that others can read, is not moved."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import sys

from qorqut_system import locks, private_files
from qorqut_system.errors import LayerError

# The app defines none of these: they are copied from the extension (``extensions/mail/code/qorqut_mail``), the host's engine
# package (``qorqut.mail_engine``) and the launcher (``tools/distribution/native_launch.py``). The extension's own package is not
# importable here: the runtime carries its code as a folder, not as a wheel.
MAIL_ID = 'mail'
OLD_FOLDER = 'private/mail-engine'
DATABASE_LOCK = 'engine.sqlite3.lock'
MAIL_CARRY_FAILED = ("The email engine's old files could not be fully carried over; what was left in place is tried again at "
                     "the next start.")
MAIL_CARRY_RUNNING = ("The email engine is still running, so its old files were left in place; they are carried over at the "
                      "next start.")
MAIL_CARRY_CONFLICT = ("The email engine already has files in its new folder that differ from the old ones; the new files are "
                       "kept and the old ones were left in place.")


def _private_directories(folder):
    """Make ``folder`` and its parents below ``private/``, each a 0700 directory owned by this user; True when they are
    private.

    The same rules as the app's private files (``qorqut.private_files``): a symlink, another owner or any group or world
    access is refused, never quietly fixed, and a failure to make or read one is no failure of the start."""
    try:
        for directory in (folder.parents[1], folder.parent):
            private_files.require_private_directory(directory, create=True)
    except (OSError, LayerError):
        return False
    return True


def _held(old):
    """Whether an engine still holds the database's lock in ``old``: it is then running, and nothing may be moved. No lock file
    means nothing runs."""
    try:
        with locks.lock(old, DATABASE_LOCK, exclusive=True, wait=False, create=False):
            return False
    except BlockingIOError:
        return True
    except (OSError, LayerError):
        return False


def carry_over(instance):
    """Carry one installation made before the email engine came under the extension contract over to it; True when it had
    anything to carry.

    The engine's folder is moved by one rename into the extension's private folder. A folder that cannot be carried stays where
    it is for the next start. Nothing here raises, and failures and differences are said in fixed lines without a path."""
    try:
        return _carry_over(instance)
    except Exception:
        print(MAIL_CARRY_FAILED, file=sys.stderr)
        return False


def _carry_over(instance):
    instance = Path(instance)
    old = instance / OLD_FOLDER
    if not os.path.lexists(old):
        return False
    if _held(old):
        print(MAIL_CARRY_RUNNING, file=sys.stderr)
        return True
    folder = instance / 'private' / 'extensions' / MAIL_ID
    try:
        private_files.require_private_directory(old)
    except (OSError, LayerError):
        print(MAIL_CARRY_FAILED, file=sys.stderr)
        return True
    if not _private_directories(folder):
        print(MAIL_CARRY_FAILED, file=sys.stderr)
        return True
    if os.path.lexists(folder):
        try:
            os.rmdir(folder)           # only an empty folder is in the way
        except OSError:
            print(MAIL_CARRY_CONFLICT, file=sys.stderr)
            return True
    os.rename(old, folder)
    private_files.sync_folder(folder.parent)
    private_files.sync_folder(old.parent)
    if os.path.lexists(old) or not folder.is_dir():
        print(MAIL_CARRY_FAILED, file=sys.stderr)
    return True


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Carry an installation made before the email engine came under the extension "
                                                 "contract over to it (starts nothing; always exits 0).")
    parser.add_argument('--instance-root', required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        carry_over(args.instance_root)
    except Exception:                             # the start goes on whatever happened here; no trace near a value
        print(MAIL_CARRY_FAILED, file=sys.stderr)
    return 0


if __name__ == '__main__':
    sys.exit(main())
