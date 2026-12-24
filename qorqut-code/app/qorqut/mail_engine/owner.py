"""The three private files that let the mail supervisor prove what it started: the ownership record, the launch note and
the stop request.

``owner.json`` is written by the engine itself, at the one moment it holds its database lock, and removed when it lets the
lock go. It names this instance, the engine's own process birth, the launch it came from and the lock file it holds.
``launch.json`` is written by the supervisor, before every spawn and again when it publishes an endpoint; it names the
launch and, once known, the endpoint of that launch. ``stop.json`` is a request from the supervisor to a proved engine,
naming that engine and that launch.

None of these files holds a token, a credential or a path outside the instance, and nothing here logs. A missing file is
``ABSENT``: the only evidence it gives is that the file is not there. A file that cannot be read, parsed or verified is
``INVALID``, and for the ownership record ``DAMAGED``: it exists and it is not a record of this format and this instance,
so it counts as earlier evidence and never as a different one. The ownership record has one more result: a whole,
well-typed record that names another instance is ``FOREIGN``. Only ``VALID`` is a whole, well-typed record of this
instance, and its fields are compared as whole objects, so a record with one field changed never verifies.
"""

from __future__ import annotations

import json
from pathlib import Path
import time

from qorqut_system.identity import matches, parent_volume
from qorqut_system.supervised_process import ProcessBirth

from . import files

OWNER_FILE = "owner.json"
LAUNCH_FILE = "launch.json"
STOP_FILE = "stop.json"
FORMAT = 1
MAX_BYTES = 4096

ABSENT = "absent"
DAMAGED = "damaged"
FOREIGN = "foreign"
INVALID = "invalid"
VALID = "valid"

OWNER_FIELDS = frozenset({"format", "instance", "launch", "pid", "birth", "lock", "created_at"})
LAUNCH_FIELDS = frozenset({"format", "instance", "launch"})
LAUNCH_PUBLISHED_FIELDS = LAUNCH_FIELDS | {"url", "pid", "started_at"}
STOP_FIELDS = frozenset({"format", "instance", "launch", "pid", "birth", "requested_at"})


def instance_text(paths) -> str:
    """The instance root as the text every record uses to say which instance it belongs to."""
    return str(Path(paths.instance_root).resolve())


def now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _is_text(value, *, nonempty=True) -> bool:
    return isinstance(value, str) and (bool(value) or not nonempty)


def _is_pid(value) -> bool:
    """A launcher pid: a process id on this platform, by the platform module's own rule."""
    try:
        ProcessBirth(value, "-")
    except (TypeError, ValueError):
        return False
    return True


def _is_process(pid, birth) -> bool:
    """A recorded process: an id and its non-empty identity, checked together the way the platform does."""
    try:
        ProcessBirth(pid, birth)
    except (TypeError, ValueError):
        return False
    return True


def _is_lock(value) -> bool:
    if not isinstance(value, dict) or set(value) != {"name", "identity"}:
        return False
    identity = value["identity"]
    return (_is_text(value["name"]) and isinstance(identity, list) and len(identity) == 2
            and all(type(part) is int for part in identity))


def _is_owner(value) -> bool:
    return (_is_text(value["instance"]) and _is_text(value["launch"]) and _is_process(value["pid"], value["birth"])
            and _is_lock(value["lock"]) and _is_text(value["created_at"]))


def _is_launch(value) -> bool:
    return _is_text(value["instance"]) and _is_text(value["launch"])


def _is_published(value) -> bool:
    return (_is_launch(value) and _is_text(value["url"]) and _is_pid(value["pid"]) and _is_text(value["started_at"]))


def _is_stop(value) -> bool:
    return (_is_text(value["instance"]) and _is_text(value["launch"]) and _is_process(value["pid"], value["birth"])
            and _is_text(value["requested_at"]))


_CHECKS = {
    OWNER_FILE: ((OWNER_FIELDS, _is_owner),),
    LAUNCH_FILE: ((LAUNCH_FIELDS, _is_launch), (LAUNCH_PUBLISHED_FIELDS, _is_published)),
    STOP_FILE: ((STOP_FIELDS, _is_stop),),
}


def _load(directory, name, *, instance, shapes, split=False) -> tuple[str, dict | None]:
    """``(ABSENT, None)`` when the file is confirmed missing; ``(VALID, value)`` when it is a record of this format, this
    shape and this instance with well-typed fields; otherwise the broken result, ``INVALID`` or, with ``split``, the two
    the ownership record tells apart: ``FOREIGN`` for a whole, well-typed record naming another instance, ``DAMAGED`` for
    everything else that exists and is not valid.

    ``read_private`` reports ``None`` exactly for a missing file; an unreadable one raises, and an empty one is ``b""``.
    Both, and anything that does not parse or verify, count as the file being there: earlier evidence.
    """
    broken = DAMAGED if split else INVALID
    try:
        raw = files.read_private(Path(directory) / name, max_bytes=MAX_BYTES)
    except Exception:  # noqa: BLE001 - the file exists but cannot be read, which is broken evidence
        return broken, None
    if raw is None:
        return ABSENT, None
    if not raw:
        return broken, None
    try:
        value = json.loads(raw)
    except (ValueError, UnicodeError, RecursionError):
        return broken, None
    if not isinstance(value, dict) or type(value.get("format")) is not int or value.get("format") != FORMAT:
        return broken, None
    for fields, check in shapes:
        if set(value) == fields and check(value):
            if value["instance"] == instance:
                return VALID, value
            return (FOREIGN if split else INVALID), None
    return broken, None


def _write(directory, name, value) -> None:
    files.write_private(Path(directory), name, json.dumps(value, sort_keys=True).encode())


# -- the ownership record ------------------------------------------------------------------------------------------
def read_owner(directory, instance) -> tuple[str, dict | None]:
    """``(ABSENT, None)``, ``(DAMAGED, None)``, ``(FOREIGN, None)`` or ``(VALID, record)`` for the ownership record.

    ``FOREIGN`` is a whole, well-typed record that names another instance folder; ``DAMAGED`` is every other present file
    that is not a valid record, an unreadable one included. The decision takes the same action for both; the reason it
    reports is what tells them apart.
    """
    return _load(directory, OWNER_FILE, instance=instance, shapes=_CHECKS[OWNER_FILE], split=True)


def owner_record(*, instance, launch, pid, birth, lock_name, lock_identity) -> dict:
    return {"format": FORMAT, "instance": instance, "launch": launch, "pid": int(pid), "birth": birth,
            "lock": {"name": lock_name, "identity": [int(lock_identity[0]), int(lock_identity[1])]}, "created_at": now()}


def write_owner(directory, value) -> None:
    _write(directory, OWNER_FILE, value)


def remove_owner(directory) -> None:
    files.remove_private(Path(directory), OWNER_FILE)


# -- the launch note -----------------------------------------------------------------------------------------------
def read_launch(directory, instance) -> tuple[str, dict | None]:
    """``(ABSENT, None)``, ``(INVALID, None)`` or ``(VALID, note)``: three fields before the endpoint is published, six after."""
    return _load(directory, LAUNCH_FILE, instance=instance, shapes=_CHECKS[LAUNCH_FILE])


def launch_note(*, instance, launch) -> dict:
    return {"format": FORMAT, "instance": instance, "launch": launch}


def published_note(note, *, url, pid, started_at) -> dict:
    """The launch note with the endpoint of that launch. Never the endpoint token or anything derived from it."""
    return {**note, "url": url, "pid": int(pid), "started_at": started_at}


def write_launch(directory, value) -> None:
    if set(value) not in (LAUNCH_FIELDS, LAUNCH_PUBLISHED_FIELDS):
        raise ValueError("The launch note does not have its exact fields")
    _write(directory, LAUNCH_FILE, value)


def remove_launch(directory) -> None:
    files.remove_private(Path(directory), LAUNCH_FILE)


# -- the stop request ----------------------------------------------------------------------------------------------
def read_stop(directory, instance) -> tuple[str, dict | None]:
    """``(ABSENT, None)``, ``(INVALID, None)`` or ``(VALID, request)`` for the stop request in place."""
    return _load(directory, STOP_FILE, instance=instance, shapes=_CHECKS[STOP_FILE])


def stop_request(*, instance, launch, pid, birth) -> dict:
    return {"format": FORMAT, "instance": instance, "launch": launch, "pid": int(pid), "birth": birth, "requested_at": now()}


def write_stop(directory, value) -> None:
    _write(directory, STOP_FILE, value)


def remove_stop(directory) -> None:
    files.remove_private(Path(directory), STOP_FILE)


# -- a saved lock file ---------------------------------------------------------------------------------------------
def lock_matches(saved, *, directory, name, identity) -> bool:
    """Whether a saved ``{"name", "identity"}`` lock still names the live lock file ``directory/name``.

    Same name, same inode, and the file living on the live volume of the folder that holds it. The saved device number
    may be from an earlier boot, so it is not compared with the live one directly.
    """
    if not isinstance(saved, dict) or set(saved) != {"name", "identity"} or saved["name"] != name:
        return False
    first = saved["identity"]
    if not (isinstance(first, list) and len(first) == 2 and all(type(part) is int for part in first)):
        return False
    try:
        volume = parent_volume(Path(directory) / name)
    except OSError:
        return False
    return matches({"device": first[0], "inode": first[1]},
                   {"device": identity[0], "inode": identity[1]}, volume)