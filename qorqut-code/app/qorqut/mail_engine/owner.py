from __future__ import annotations

import json
from pathlib import Path
import time

from qorqut_system.identity import matches, parent_volume
from qorqut_system.supervised_process import ProcessBirth

from . import files

OWNER_FILE, LAUNCH_FILE, STOP_FILE = "owner.json", "launch.json", "stop.json"
FORMAT = 1
MAX_BYTES = 4096
ABSENT, DAMAGED, FOREIGN, INVALID, VALID = "absent", "damaged", "foreign", "invalid", "valid"

LAUNCH_FIELDS = frozenset({"format", "instance", "launch"})
LAUNCH_PUBLISHED_FIELDS = LAUNCH_FIELDS | {"url", "pid", "started_at"}
OWNER_FIELDS = LAUNCH_FIELDS | {"pid", "birth", "lock", "created_at"}
STOP_FIELDS = LAUNCH_FIELDS | {"pid", "birth", "requested_at"}


def instance_text(paths) -> str:
    return str(Path(paths.instance_root).resolve())


def now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _text(value):
    return isinstance(value, str) and bool(value)


def _lock(value):
    if not isinstance(value, dict) or set(value) != {"name", "identity"}:
        return False
    identity = value["identity"]
    return isinstance(identity, list) and len(identity) == 2 and all(type(part) is int for part in identity)


def _well_typed(record):
    try:
        if "pid" in record:  # a published launch note has a pid but no birth
            ProcessBirth(record["pid"], record.get("birth", "-"))
    except (TypeError, ValueError):
        return False
    if "lock" in record and not (_lock(record["lock"]) and _text(record["lock"]["name"])):
        return False
    return all(_text(value) for key, value in record.items() if key not in {"format", "pid", "birth", "lock"})


def _read(directory, name, instance, shapes, broken=INVALID, foreign=INVALID):
    """``ABSENT`` only for a missing file: anything present that does not verify is ``broken``."""
    try:
        raw = files.read_private(Path(directory) / name, max_bytes=MAX_BYTES)
        if raw is None:
            return ABSENT, None
        record = json.loads(raw)
    except Exception:
        return broken, None
    if (isinstance(record, dict) and type(record.get("format")) is int and record["format"] == FORMAT
            and set(record) in shapes and _well_typed(record)):
        return (VALID, record) if record["instance"] == instance else (foreign, None)
    return broken, None


def read_owner(directory, instance) -> tuple[str, dict | None]:
    return _read(directory, OWNER_FILE, instance, (OWNER_FIELDS,), DAMAGED, FOREIGN)


def read_launch(directory, instance) -> tuple[str, dict | None]:
    return _read(directory, LAUNCH_FILE, instance, (LAUNCH_FIELDS, LAUNCH_PUBLISHED_FIELDS))


def read_stop(directory, instance) -> tuple[str, dict | None]:
    return _read(directory, STOP_FILE, instance, (STOP_FIELDS,))


def _record(instance, launch, **more):
    return {"format": FORMAT, "instance": instance, "launch": launch, **more}


def owner_record(*, instance, launch, pid, birth, lock_name, lock_identity) -> dict:
    lock = {"name": lock_name, "identity": [int(lock_identity[0]), int(lock_identity[1])]}
    return _record(instance, launch, pid=int(pid), birth=birth, lock=lock, created_at=now())


def launch_note(*, instance, launch) -> dict:
    return _record(instance, launch)


def published_note(note, *, url, pid, started_at) -> dict:
    return note | {"url": url, "pid": int(pid), "started_at": started_at}


def stop_request(*, instance, launch, pid, birth) -> dict:
    return _record(instance, launch, pid=int(pid), birth=birth, requested_at=now())


def _write(directory, name, value):
    files.write_private(Path(directory), name, files.encoded(value))


def write_owner(directory, value) -> None:
    _write(directory, OWNER_FILE, value)


def write_launch(directory, value) -> None:
    if set(value) not in (LAUNCH_FIELDS, LAUNCH_PUBLISHED_FIELDS):
        raise ValueError("The launch note does not have its exact fields")
    _write(directory, LAUNCH_FILE, value)


def write_stop(directory, value) -> None:
    _write(directory, STOP_FILE, value)


def remove_owner(directory) -> None:
    files.remove_private(directory, OWNER_FILE)


def remove_launch(directory) -> None:
    files.remove_private(directory, LAUNCH_FILE)


def remove_stop(directory) -> None:
    files.remove_private(directory, STOP_FILE)


def lock_matches(saved, *, directory, name, identity) -> bool:
    """The saved device number may predate a reboot, so the match goes through the volume that holds the file now."""
    if not _lock(saved) or saved["name"] != name:
        return False
    try:
        volume = parent_volume(Path(directory) / name)
    except OSError:
        return False
    device, inode = saved["identity"]
    return matches({"device": device, "inode": inode}, {"device": identity[0], "inode": identity[1]}, volume)
