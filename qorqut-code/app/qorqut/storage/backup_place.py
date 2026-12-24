"""Where the backups of the nightly kind go: ``config/backup.json``, or the place inside the installation.

The file has one field, ``{"folder": "/media/disk/qorqbot-backups"}``. It is read at the start of the service. Whether its
folder is there and holds only backups is looked at before each backup. Nothing here makes or changes a folder."""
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


def configured(paths):
    """The folder that the file names, with its links resolved, or ``None`` without a file."""
    try:
        with (paths.instance_root / FILE).open("rb") as source:
            value = json.loads(source.read(16 * 1024))
        if set(value) != {"folder"} or not Path(value["folder"]).is_absolute():
            raise ValueError
        folder, operations = (Path(os.path.realpath(path)) for path in (value["folder"], paths.operations))
        if folder.is_relative_to(operations) and folder != operations / ".runtime/backups":
            raise ValueError
        return folder
    except FileNotFoundError:
        return None
    except (OSError, ValueError, TypeError) as error:
        raise _refused(WRONG) from error


def holds_only_backups(folder):
    """Refuse a folder with anything else in it: it is made private, and nothing of the owner's may be mixed with backups."""
    for entry in os.scandir(folder):
        if entry.name.startswith(".incomplete-") or entry.name == ".DS_Store":      # macOS writes that one into any folder it shows
            continue
        try:
            backup = str(UUID(entry.name)) == entry.name and entry.is_dir(follow_symlinks=False)
        except ValueError:
            backup = False
        if not backup:
            raise _refused(ONLY_BACKUPS)


def check(folder):
    """Whether a configured ``folder`` can take tonight's backup. It is never made here: the copy could land on another disk."""
    try:
        if folder.is_dir():
            return holds_only_backups(folder)
    except OSError:     # a disk that does not answer, or a folder that cannot be read
        pass
    raise _refused(NOT_THERE)


def for_nightly(paths):
    """The folder for the nightly job, ``None`` for the place inside, and the look at it before each backup. A wrong file
    stops no start: every backup is then refused with the reason, and none goes to another place."""
    try:
        folder = configured(paths)
    except DomainError as error:
        wrong = error

        def look():
            raise wrong
        return None, look
    return folder, lambda: None if folder is None else check(folder)


def home(paths):
    """The whole Qorqbot folder: the package that holds this installation, or the installation's own folder."""
    root = Path(os.path.realpath(paths.instance_root))
    return root.parent if (root.parent / "qorqbot").is_file() and (root.parent / "runtime").is_dir() else root


def chosen(paths, folder):
    """The folder of ``backup --to``, with its links resolved. Nothing is made or changed yet."""
    folder = Path(os.path.realpath(folder))
    if folder.is_relative_to(home(paths)):
        raise _refused(INSIDE)
    if not folder.parent.is_dir():
        raise _refused(f"The folder above {folder} is not there. Is the disk connected?")
    if folder.exists():
        if not folder.is_dir():
            raise _refused(ONLY_BACKUPS)
        holds_only_backups(folder)
    return folder


def told(paths):
    """What the owner is told about the place of the nightly backups, or ``None`` when they go to a folder outside."""
    try:
        folder = configured(paths)
        if folder is None or folder.is_relative_to(home(paths)):
            return KEPT_INSIDE
        check(folder)
    except DomainError as error:
        return error.message
    return None
