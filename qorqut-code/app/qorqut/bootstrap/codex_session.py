"""Linux Codex hook lifecycle: the verified native process identity and the transcript snapshot at a turn or session end."""

import argparse
import os
from pathlib import Path
import sys
import uuid

from qorqut_operations.errors import DomainError
from qorqut_system import platform, private_files
from .activity_hook import codex_home, holds_owner, lock_holder, pid_identity, stat_fields
from .client import load_registration
from .transcript_snapshot import read_hook, run as snapshot_transcript

PROC_ROOT = Path("/proc")
# What a managed host's app-server ends in; exec, queue, TUI and websocket servers never do.
APP_SERVER_TAIL = (b"app-server", b"--listen", b"stdio://")
WRITER_LOCKS = "thread-writer-locks"


def runs_app_server(argv):
    argv = list(argv)
    if argv and argv[-1] == b"":
        argv.pop()
    return len(argv) > 3 and tuple(argv[-3:]) == APP_SERVER_TAIL and not {b"exec", b"queue"} & set(argv[:-3])


def process_identity(pid):
    return pid_identity(pid, PROC_ROOT, platform.family() == "mac")


def owner_alive(owner):
    return holds_owner(owner, PROC_ROOT, process_identity, platform.family() == "mac")


def owner_process(owner):
    """The ``pid:start`` part of an owner string (``pid:start[:fd:device:inode]``), or None."""
    parts = owner.split(":") if isinstance(owner, str) else []
    valid = len(parts) in (2, 5) and all(part.isascii() and part.isdigit() for part in parts)
    return ":".join(parts[:2]) if valid else None


def thread_owner(pid, session_id, home=None):
    """The held-writer-lock owner of the thread in ``pid``; ``home=False`` accepts any Codex home."""
    if platform.family() == "mac":
        return None
    try:
        name = f"{uuid.UUID(session_id)}.lock"
    except (ValueError, AttributeError, TypeError):
        return None
    expected = None if home is False else codex_home(home) / WRITER_LOCKS / name
    identity = process_identity(pid)
    if not identity:
        return None

    def wanted(descriptor):
        target = Path(private_files.read_link(descriptor))
        return target == expected if expected else target.name == name and target.parent.name == WRITER_LOCKS

    try:
        return lock_holder(PROC_ROOT / str(pid) / "fd", wanted, identity, owner_alive)
    except OSError:
        return None


def hosted_session_process(session_id, workspace, agent_id):
    """``(pid:start, host)`` when the nearest ``codex`` above this hook is the app-server of a managed host of this
    agent, holding this thread's writer lock on Linux; else None. A filter: the service verifies the claim."""
    from .native_binding import managed_host
    mac = platform.family() == "mac"
    if mac:
        from qorqut import process_info
    pid = os.getppid()
    for _ in range(12):
        try:
            if mac:
                started = process_info.start_token(pid)
                executable = process_info.exe(pid)
                argv = [arg.encode() for arg in process_info.cmdline(pid)]
                if process_info.start_token(pid) != started:
                    return None
            else:
                process = PROC_ROOT / str(pid)
                executable = Path(str(private_files.read_link(process / "exe")).removesuffix(" (deleted)"))
                argv = (process / "cmdline").read_bytes().split(b"\0")
            if executable.name == "codex":
                if not runs_app_server(argv):
                    return None
                host = managed_host(workspace, pid, agent_id, runtime="codex")
                identity = process_identity(pid)
                if host is None or identity is None:
                    return None
                proven = (identity == f"{pid}:{started}" if mac
                          else owner_process(thread_owner(pid, session_id) or "") == identity)
                return (identity, host) if proven else None
            pid = process_info.parent_pid(pid) if mac else int(stat_fields(PROC_ROOT, pid)[1])
            if pid <= 1:
                return None
        except (OSError, ValueError, IndexError):
            return None
    return None


def finish(hook, registration_path, *, diagnostics=sys.stderr):
    if hook.get("hook_event_name") == "SessionEnd":
        if hook.get("cwd") != load_registration(registration_path)["workspace"]:
            raise DomainError("registration_conflict", "Codex exit workspace does not match its registration")
    snapshot_transcript(hook, registration_path, runtime="codex", diagnostics=diagnostics)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--registration", type=Path, required=True)
    args = parser.parse_args()
    try:
        hook = read_hook(262_144)
        if hook.get("hook_event_name") not in {"Stop", "SessionEnd"}:
            raise ValueError("invalid lifecycle hook")
        finish(hook, args.registration)
    except (DomainError, OSError, ValueError, KeyError):
        sys.stderr.write("Qorqut could not finish this Codex lifecycle hook.\n")
    sys.stdout.write("{}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
