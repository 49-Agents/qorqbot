"""The one pending change of a downloadable extension: staged while the service runs, applied at the next start.

Each step of applying is a rename that the next step can see, so an interrupted start finishes the change at the next
one. Everything read from the change file is checked before a path is built from it.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import logging
import os
from pathlib import Path
import re
import shutil
import tarfile
import threading
import urllib.request
import uuid

from qorqut.bootstrap import extension_bundle as bundles, extension_deps
from qorqut.bootstrap.extension_install import _read, _save
from qorqut.extensions import EXTENSION_ID
from qorqut.private_files import require_private_directory
from qorqut_operations.contracts import DomainError

LOGGER = logging.getLogger(__name__)
_STAGING = threading.Lock()  # "none waits" and the staging are one step
CHANGE = "extension-change.json"
STAGING = ".staging"
BACKUPS = "extension-backups"
INSTALL, UPDATE, REMOVE = "install", "update", "remove"
ACTIONS = (INSTALL, UPDATE, REMOVE)
DONE, FAILED = "done", "failed"
CHANGE_KEYS = frozenset({"format", "change_id", "action", "id", "version", "sha256", "staged", "requested_by",
                         "signoff_id", "delete_data", "result"})
CHANGE_ID = re.compile(r"^[0-9a-f]{32}$")
WAITING = "Another extension change is waiting for Qorqbot to restart."
DELETED = "Its private data was deleted."
NOT_DELETED = "Its private data was not deleted, because its private folder is not a plain folder."
PARTLY_DELETED = "Its private data could not be deleted completely."
_fault_hook = lambda _phase: None  # tests interrupt a start after a phase


@dataclass(frozen=True)
class Outcome:
    """``note`` says why nothing was staged, or that the change waits for the next start."""
    staged: bool
    note: str | None = None
    kind: str | None = field(default=None, compare=False)  # why not staged, for ``not_done``


class _Refused(ValueError):
    def __init__(self, kind, message):
        super().__init__(message)
        self.kind = kind


def change_path(paths) -> Path:
    return paths.instance_root / "config" / CHANGE


def staging(paths) -> Path:
    return paths.installed_extensions / STAGING


def _staged_folder(paths, sha256, ext_id) -> Path:
    return staging(paths) / sha256 / ext_id


def _problem(paths, change) -> str | None:
    if (not isinstance(change, dict) or set(change) != CHANGE_KEYS or type(change["format"]) is not int
            or change["format"] != 1):
        return "it is not a change file of this version"
    action, ext_id, change_id, result = (change[key] for key in ("action", "id", "change_id", "result"))
    if action not in ACTIONS:
        return "its action is unknown"
    if not isinstance(ext_id, str) or not EXTENSION_ID.fullmatch(ext_id):
        return "its id is not an extension id"
    if not isinstance(change_id, str) or not CHANGE_ID.fullmatch(change_id):
        return "its change id is not one Qorqbot makes"
    if any(change[key] is not None and not isinstance(change[key], str) for key in ("requested_by", "signoff_id")):
        return "it names who asked in a form Qorqbot does not write"
    if type(change["delete_data"]) is not bool:
        return "its delete_data is not true or false"
    if result is not None and not (isinstance(result, dict) and set(result) == {"state", "note"}
                                   and result["state"] in (DONE, FAILED)
                                   and (result["note"] is None or isinstance(result["note"], str))):
        return "its result is not one Qorqbot writes"
    version, sha256, staged = (change[key] for key in ("version", "sha256", "staged"))
    if action == REMOVE:
        if (version, sha256, staged) != (None, None, None):
            return "a removal names a version, a bundle or a staged folder"
        return None
    if change["delete_data"]:
        return "an install or update says to delete data"
    if not isinstance(sha256, str) or not bundles.SHA256.fullmatch(sha256):
        return "its bundle checksum is not a sha256"
    if not isinstance(version, str):
        return "it has no version"
    if not isinstance(staged, str) or Path(staged).resolve() != _staged_folder(paths, sha256, ext_id).resolve():
        return "its staged folder is not the one in the staging folder of this instance"
    return None


def pending(paths) -> dict | None:
    """A file that is not a valid change is set aside, so it never blocks a start."""
    path = change_path(paths)
    if not os.path.lexists(path):
        return None
    try:
        change = _read(path)
    except (OSError, ValueError, DomainError):
        reason = "it cannot be read as JSON"
    else:
        reason = _problem(paths, change)
        if not reason:
            return change
    aside = path.with_name(f"{path.name}.refused-{uuid.uuid4().hex}")
    os.rename(path, aside)
    LOGGER.warning("extension_change_refused reason=%s set_aside=%s", reason, aside.name)
    return None


def _new_change(action, ext_id, version, sha256, staged, requested_by, signoff_id, delete_data=False):
    return {"format": 1, "change_id": uuid.uuid4().hex, "action": action, "id": ext_id, "version": version,
            "sha256": sha256, "staged": staged, "requested_by": requested_by, "signoff_id": signoff_id,
            "delete_data": delete_data, "result": None}


def _default_restart(reason):
    from qorqut.service.restart import request_restart
    return request_restart(reason)


def _write(paths, change, restart, reason, undo) -> Outcome:
    """Write the change file and ask for the restart; a failure removes the file and runs ``undo``."""
    path = change_path(paths)
    try:
        config = require_private_directory(paths.instance_root / "config", create=True)
        _save(config / CHANGE, change)
        asked = (restart or _default_restart)(reason)
    except Exception as exc:  # noqa: BLE001 - whatever failed, nothing is left staged
        if os.path.lexists(path):
            path.unlink()
        undo()
        return Outcome(False, f"The change could not be written or the restart could not be asked for: {exc}",
                       f"not_written:{exc.__class__.__name__}")
    if not asked:
        return Outcome(True, "Qorqbot could not be asked to restart, so the change is applied at its next start.")
    return Outcome(True)


def _download(url, target, size):
    """At most ``size`` bytes into the new file ``target``."""
    try:
        with urllib.request.urlopen(url, timeout=60) as response, target.open("xb") as output:
            written = 0
            while chunk := response.read(1024 * 1024):
                written += len(chunk)
                if written > size:
                    raise _Refused("too_large", f"The bundle is larger than the {size} bytes the index gives.")
                output.write(chunk)
    except OSError as exc:
        raise _Refused("not_downloaded", f"The bundle could not be downloaded or unpacked: {exc}") from exc


def stage(paths, entry, bundle, *, requested_by=None, signoff_id=None, restart=None, counted=None) -> Outcome:
    """Download, check and unpack the bundle of an index entry and ask for the restart; all or nothing. ``counted``
    are the extension ids whose wheels its own are judged with (None: those of ``counted``)."""
    with _STAGING:
        return _stage(paths, entry, bundle, requested_by, signoff_id, restart, counted)


def counted(paths, ext_id) -> set[str]:
    """The other extensions whose ``deps/site/`` a start would put on the path."""
    from qorqut import extension_registry as registry
    found = registry.discover(paths, app_version=registry.app_version(), platform=registry.current_platform())
    return {item.id for item in found if item.fine and item.id != ext_id}


def _stage(paths, entry, bundle, requested_by, signoff_id, restart, counted_ids) -> Outcome:
    if pending(paths) is not None:
        return Outcome(False, WAITING, "waiting")
    if not EXTENSION_ID.fullmatch(entry.id) or not bundles.SHA256.fullmatch(bundle.sha256):
        return Outcome(False, "The index entry does not name an extension and a bundle checksum.", "invalid_entry")
    area = staging(paths)
    archive, unpacked = area / f"{bundle.sha256}.tar.gz", area / bundle.sha256

    def undo():
        archive.unlink(missing_ok=True)
        shutil.rmtree(unpacked, ignore_errors=True)
    try:
        undo()  # what a failed earlier attempt left
        area.mkdir(mode=0o700, parents=True, exist_ok=True)
        _download(bundle.url, archive, bundle.size)
        with archive.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != bundle.sha256:
                raise _Refused("checksum", "The downloaded bundle does not have the checksum the index gives.")
        if found := bundles.check_bundle(archive):
            raise _Refused("bundle_check", "The bundle does not pass its check: " + " ".join(found))
        header = bundles.unpack(archive, unpacked)
        if (header["id"], header["version"]) != (entry.id, entry.version):
            raise _Refused("other_version",
                           f"The bundle holds {header['id']} {header['version']}, not {entry.id} {entry.version}.")
        if header["platform"] != bundle.platform:
            raise _Refused("other_platform", f"The bundle is for {header['platform']}, not {bundle.platform}.")
        archive.unlink()
        try:
            other = extension_deps.others(paths.installed_extensions, entry.id,
                                          counted(paths, entry.id) if counted_ids is None else counted_ids)
        except Exception as error:  # noqa: BLE001 - a judgement that fails is the change's sentence
            raise extension_deps.DepsError(extension_deps.not_judged(error, entry.id)) from None
        extension_deps.prepare(unpacked / entry.id, other=other)
    except extension_deps.DepsError as exc:
        undo()
        return Outcome(False, str(exc), "dependencies")
    except (OSError, ValueError, tarfile.TarError) as exc:
        undo()
        invalid = isinstance(exc, ValueError)
        return Outcome(False, str(exc) if invalid else f"The bundle could not be downloaded or unpacked: {exc}",
                       getattr(exc, "kind", None) or ("invalid_bundle" if invalid else "not_unpacked"))
    action = UPDATE if (paths.installed_extensions / entry.id).is_dir() else INSTALL
    change = _new_change(action, entry.id, entry.version, bundle.sha256,
                         str(_staged_folder(paths, bundle.sha256, entry.id)), requested_by, signoff_id)
    return _write(paths, change, restart, f"{action} extension {entry.id} {entry.version}", undo)


def stage_removal(paths, ext_id, *, requested_by=None, signoff_id=None, delete_data=False, restart=None) -> Outcome:
    """``delete_data`` also deletes the extension's private folder."""
    with _STAGING:
        if pending(paths) is not None:
            return Outcome(False, WAITING, "waiting")
        if (not isinstance(ext_id, str) or not EXTENSION_ID.fullmatch(ext_id)
                or not (paths.installed_extensions / ext_id).is_dir()):
            return Outcome(False, f"No downloaded extension {ext_id!r} is installed.", "not_installed")
        if type(delete_data) is not bool:
            return Outcome(False, "Whether to delete the extension's data is not true or false.", "invalid_request")
        change = _new_change(REMOVE, ext_id, None, None, None, requested_by, signoff_id, delete_data)
        reason = f"remove extension {ext_id}{' and delete its data' if delete_data else ''}"
        return _write(paths, change, restart, reason, lambda: None)


def _move_to_backup(target, backup):
    backup.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.rename(target, backup)


def _refusal(paths, change, staged, selection, owner) -> str | None:
    """Why the staged folder cannot be moved in, else None after its tables are made."""
    from qorqut.bootstrap.extension_tables import make_staged
    from qorqut.extension_contract import check_folder

    if findings := check_folder(staged):
        return "The staged folder breaks the contract: " + findings[0]
    ext_id = change["id"]
    # Judged again: the app that starts now may be another than the one that staged it.
    try:
        other = extension_deps.others(paths.installed_extensions, ext_id, counted(paths, ext_id))
        if extension_deps.missing_site(staged):
            extension_deps.prepare(staged, other=other)
        problem = extension_deps.findings(staged, installed=True, other=other)
    except extension_deps.DepsError as error:
        problem = str(error)
    except Exception as error:  # noqa: BLE001 - recorded as the change's failure, so the start goes on
        problem = extension_deps.not_judged(error, ext_id)
    if problem:
        return problem
    return make_staged(paths, selection, change["change_id"], staged, ext_id, change["version"], ownership=owner)


def _moved_in(target, change):
    from qorqut.extension_contract import ContractError, load_manifest
    try:
        return load_manifest(target).version == change["version"]
    except ContractError:
        return False


def _apply(paths, change, selection, owner):
    """The folder moves of one checked change, each safe to repeat. Returns the result."""
    target = paths.installed_extensions / change["id"]
    backup = paths.instance_root / BACKUPS / change["change_id"] / change["id"]
    if change["action"] == REMOVE:
        if target.is_dir():
            _move_to_backup(target, backup)
        _fault_hook("moved")
        return {"state": DONE, "note": _delete_data(paths, change["id"]) if change["delete_data"] else None}
    staged = _staged_folder(paths, change["sha256"], change["id"])

    def failed(note):
        if backup.is_dir() and not os.path.lexists(target):
            os.rename(backup, target)
        return {"state": FAILED, "note": note}

    if staged.is_dir():
        note = _refusal(paths, change, staged, selection, owner)
        if note is not None:
            shutil.rmtree(staged.parent)
            return failed(note)
        if target.is_dir():
            _move_to_backup(target, backup)
        _fault_hook("backed-up")
        os.rename(staged, target)
        _fault_hook("moved")
    elif not target.is_dir() or not _moved_in(target, change):
        return failed("The staged folder is gone, so nothing was changed.")
    if staged.parent.is_dir():
        shutil.rmtree(staged.parent)
    return {"state": DONE, "note": None}


def _delete_data(paths, ext_id):
    """Delete the private folder (only a plain folder at its own place) and return the removal's note, or None."""
    from qorqut.bootstrap.extension_tables import KEPT, holds_tables
    from qorqut.extension_private import PrivateFolder
    folder = PrivateFolder(paths.instance_root, ext_id).path
    said = None
    if os.path.lexists(folder):
        if any(part.is_symlink() for part in (folder.parent.parent, folder.parent, folder)) or not folder.is_dir():
            said = NOT_DELETED
        else:
            try:
                shutil.rmtree(folder)
                said = DELETED
            except OSError as exc:
                LOGGER.warning("extension_data_not_deleted extension=%s error=%s", ext_id, exc.__class__.__name__)
                said = PARTLY_DELETED
    return " ".join(filter(None, (said, KEPT if holds_tables(paths, ext_id) else None))) or None


def apply_pending(paths, selection=None) -> None:
    """At start, before the selection is read. ``selection`` is a callable, used only when tables are made."""
    change = pending(paths)
    if change is None or change["result"] is not None:
        return
    from qorqut.service.ownership import InstanceOwnership
    if selection is None:
        from qorqut.extensions import installed_selection as selection
    owner = InstanceOwnership(paths).acquire()
    try:
        change["result"] = _apply(paths, change, selection, owner)
        _fault_hook("applied")
        _save(change_path(paths), change)
        LOGGER.info("extension_change_applied action=%s extension=%s state=%s", change["action"], change["id"],
                    change["result"]["state"])
    finally:
        owner.release()


def _what(action, delete_data):
    return f"{action} delete_data={'yes' if delete_data else 'no'}" if action == REMOVE else action


def report(change) -> None:
    # A warning, because the service's log holds only warnings and above.
    LOGGER.warning("extension_change_finished action=%s extension=%s state=%s requested_by=%s",
                   _what(change["action"], change.get("delete_data")), change["id"], change["result"]["state"],
                   change.get("requested_by") or "")


def not_done(action, ext_id, requested_by, kind, delete_data=False) -> None:
    """Log a change refused before the restart; ``kind`` is a word, never typed values or file text."""
    LOGGER.warning("extension_change_not_done action=%s extension=%s requested_by=%s reason=%s",
                   _what(action, delete_data), ext_id, requested_by or "", kind or "unknown")


def finish(paths, report=report) -> dict | None:
    """After ``sync``: report an applied change and delete its file."""
    change = pending(paths)
    if change is None or change["result"] is None:
        return None
    report(change)
    change_path(paths).unlink()
    return change
