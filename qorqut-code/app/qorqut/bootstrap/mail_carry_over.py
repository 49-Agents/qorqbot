from __future__ import annotations

import os
from pathlib import Path
import sys

from qorqut.bootstrap.carry_over_steps import (guarded, held, is_private, move, private_directories, private_folder,
                                               program, say, vacated)

OLD_FOLDER = 'private/mail-engine'
DATABASE_LOCK = 'engine.sqlite3.lock'
MAIL_CARRY_FAILED = ("The email engine's old files could not be fully carried over; what was left in place is tried again at "
                     "the next start.")
MAIL_CARRY_RUNNING = ("The email engine is still running, so its old files were left in place; they are carried over at the "
                      "next start.")
MAIL_CARRY_CONFLICT = ("The email engine already has files in its new folder that differ from the old ones; the new files are "
                       "kept and the old ones were left in place.")


def _move_engine(old, folder):
    """The line to print unless the folder was wholly moved, else None."""
    if held(old, DATABASE_LOCK):
        return MAIL_CARRY_RUNNING
    if not (is_private(old) and private_directories(folder, 2)):
        return MAIL_CARRY_FAILED
    if not vacated(folder):
        return MAIL_CARRY_CONFLICT
    move(old, folder)
    return MAIL_CARRY_FAILED if os.path.lexists(old) or not folder.is_dir() else None


def _carry_over(instance):
    instance = Path(instance)
    old = instance / OLD_FOLDER
    if not os.path.lexists(old):
        return False
    line = _move_engine(old, private_folder(instance, 'mail'))
    if line:
        say(line)
    return True


def carry_over(instance):
    return guarded(_carry_over, MAIL_CARRY_FAILED, instance)


def main(argv=None) -> int:
    return program(argv, 'the email engine', MAIL_CARRY_FAILED, lambda args: carry_over(args.instance_root))


if __name__ == '__main__':
    sys.exit(main())
