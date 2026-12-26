from contextlib import contextmanager
import json
import os
from pathlib import Path
import socket

from qorqut_system import locks, platform, private_files, processes


def atomic_json(path, value):
    path = Path(path)
    created = []
    folder = path.parent
    while not folder.exists():
        created.append(folder)
        folder = folder.parent
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = private_files.make_temporary_file(folder=path.parent, prefix=".write-")
    try:
        with open(descriptor, "w") as stream:
            json.dump(value, stream, sort_keys=True)
            stream.flush()
            os.fsync(descriptor)
        os.replace(temporary, path)
        for changed in dict.fromkeys([path.parent, *(folder.parent for folder in created)]):
            private_files.fsync_directory(changed)
    finally:
        Path(temporary).unlink(missing_ok=True)


@contextmanager
def _locked(root, name, **options):
    path = Path(root, "state", name)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as stream, locks.held(stream, **options):
        yield


def exclusion(root, *, shared=False, blocking=True):
    """Shared by launches, exclusive for switches and cleanup."""
    return _locked(root, "deployment.lock", exclusive=not shared, wait=blocking)


def reference_lock(root):
    """Serializes changes of the reference records, which holders of a shared exclusion make too."""
    return _locked(root, "reference-records.lock")


def identity(pid):
    """The token of this start of the process; None when it has ended or cannot be read."""
    try:
        if platform.family() in ("mac", "windows"):
            return None if processes.is_zombie(pid) else processes.start_token(pid)
        fields = processes.fields_as_given(pid)
        return None if fields[0] == "Z" else fields[19]
    except (OSError, IndexError):
        return None


def exited_process(pid):
    try:
        windows = platform.family() == "windows"
        return (processes.is_zombie if windows else processes.is_zombie_as_given)(pid)
    except (FileNotFoundError, ProcessLookupError):
        return True
    except (OSError, IndexError):
        return False


def local_instance():
    return {"host": socket.gethostname(), "target": "local", "target_instance": processes.machine_id(),
            "boot_id": processes.boot_id_plain(), "pid_namespace": processes.namespace_id()}


def process_state(value):
    """(alive, exited or unknown, reason); only a record of this very machine is compared with its processes."""
    here = local_instance()
    if value.get("host", here["host"]) != here["host"]:
        return "unknown", "foreign_execution_target"
    if value.get("target", "local") != "local":
        return "unknown", "target_inspection_required"
    if not all(value.get(key) for key in ("target_instance", "boot_id", "pid_namespace")):
        return "unknown", "legacy_target_identity_unproved"
    for key, state, reason in (("target_instance", "unknown", "target_instance_changed"),
                               ("boot_id", "exited", "verified_host_reboot"),
                               ("pid_namespace", "unknown", "pid_namespace_changed")):
        if value[key] != here[key]:
            return state, reason
    observed = identity(value["pid"])
    if observed == value["started"]:
        return "alive", "exact_process_lifetime"
    if observed is not None or exited_process(value["pid"]):
        return "exited", "verified_process_exit_or_pid_reuse"
    return "unknown", "unreadable_process_identity"


def _is_plain_pin(value):
    # Older launchers wrote no cached_client.
    return (isinstance(value, dict) and value.get("cached_client", False) is False
            and type(value.get("pid")) is int and value["pid"] > 0
            and isinstance(value.get("started"), str) and value["started"] != ""
            and isinstance(value.get("references"), list)
            and all(isinstance(reference, str) for reference in value["references"]))


def retire_process_pin(root, path):
    """Remove an ordinary pin whose process has provably ended; gives up instead of waiting for a launch."""
    root, path = Path(root), Path(path)
    if path.parent != root / "state/process-pins" or path.suffix != ".json":
        return False
    try:
        with exclusion(root, blocking=False), reference_lock(root):
            if any(part.is_symlink() for part in (path, *path.parents)) or path.stat().st_size > 1 << 20:
                return False
            value = json.loads(path.read_text())
            ended = _is_plain_pin(value) and process_state(value)[0] == "exited"
            if ended:
                path.unlink()
            return ended
    except (OSError, ValueError, KeyError, TypeError):
        return False
