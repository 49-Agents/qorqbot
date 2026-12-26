import json
import os
from pathlib import Path
from uuid import UUID

from qorqut_operations.contracts import DomainError

FILE = "config/backup.json"
EXAMPLE = '{"folder": "/media/disk/qorqbot-backups"}'
WRONG = (f"Nightly backups cannot be made, because the file instance/{FILE} is not right. It must look like this: {EXAMPLE}. "
         "Correct it, then restart Qorqbot.")
NOT_THERE = f"The folder for the nightly backups is not there. Connect its disk, or correct instance/{FILE}."
ONLY_BACKUPS = "Choose a folder that holds only backups."
INSIDE = "Choose a folder outside the Qorqbot folder. If that folder is lost, the backup is lost too."
KEPT_INSIDE = ("Nightly backups are kept inside the Qorqbot folder. If that folder is lost, they are lost too. To keep them "
               f"elsewhere, write the file instance/{FILE} with a folder on another disk: {EXAMPLE}. Then restart Qorqbot.")


def _refused(message):
    return DomainError("invalid_configuration", message, details={"owner_message": message})


def _resolved(path):
    return Path(os.path.realpath(path))


def _configured(paths):
    """``None`` without a file."""
    try:
        with open(paths.instance_root / FILE, "rb") as source:
            value = json.loads(source.read(16 * 1024))
        named, operations = Path(value["folder"]), _resolved(paths.operations)
        folder = _resolved(named)
        inside = folder.is_relative_to(operations) and folder != operations / ".runtime/backups"
        if len(value) > 1 or inside or not named.is_absolute():
            raise ValueError
        return folder
    except FileNotFoundError:
        return None
    except (OSError, ValueError, TypeError, KeyError) as error:
        raise _refused(WRONG) from error


def _only_backups(folder):
    for entry in os.scandir(folder):
        if entry.name.startswith(".incomplete-") or entry.name == ".DS_Store":  # macOS writes that one into any folder
            continue
        try:
            if str(UUID(entry.name)) == entry.name and entry.is_dir(follow_symlinks=False):
                continue
        except ValueError:
            pass
        raise _refused(ONLY_BACKUPS)


def _check(folder):
    """The folder is never made: with its disk away, the backup would land on another one."""
    try:
        there = folder.is_dir()
        if there:
            _only_backups(folder)
    except OSError:
        there = False
    if not there:
        raise _refused(NOT_THERE)


def for_nightly(paths):
    """A wrong file stops no start: ``check`` raises its error. The folder is ``None`` for the place inside."""
    folder = problem = None
    try:
        folder = _configured(paths)
    except DomainError as error:
        problem = error

    def check():
        if problem:
            raise problem
        if folder:
            _check(folder)
    return folder, check


def _home(paths):
    """The package around the installation, where there is one."""
    root = _resolved(paths.instance_root)
    return root.parent if (root.parent / "qorqbot").is_file() and (root.parent / "runtime").is_dir() else root


def chosen(paths, folder):
    folder = _resolved(folder)
    if folder.is_relative_to(_home(paths)):
        raise _refused(INSIDE)
    if not folder.parent.is_dir():
        raise _refused(f"The folder above {folder} is not there. Is the disk connected?")
    if folder.is_dir():
        _only_backups(folder)
    elif folder.exists():
        raise _refused(ONLY_BACKUPS)
    return folder


def told(paths):
    """``None`` when the place is a good one outside."""
    try:
        folder = _configured(paths)
        if folder is None or folder.is_relative_to(_home(paths)):
            return KEPT_INSIDE
        _check(folder)
    except DomainError as error:
        return error.message
