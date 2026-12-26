from __future__ import annotations

import contextlib
import os
from pathlib import Path
import signal
import stat
import sys
import threading
import time
from types import SimpleNamespace

from qorqut_system.supervised_process import NotThisProcess, ObservationUnavailable, own_birth, terminate_self

from . import files, owner

WATCH_SECONDS = 0.2


def _install(directory, instance, launch):
    """Wraps the engine's ``instance_lock`` so that the ownership record exists exactly while it holds its lock."""
    import engine_email.__main__ as engine

    real = engine.instance_lock

    def acquire(path):
        handle = real.acquire(path)
        try:
            # From the engine's own descriptor: the record names the file it holds, whatever is at the path now.
            held = os.fstat(handle)
            owner.write_owner(directory, owner.owner_record(
                instance=instance, launch=launch, pid=os.getpid(), birth=own_birth().identity,
                lock_name=os.path.basename(str(path)), lock_identity=(held.st_dev, held.st_ino)))
        except BaseException:
            with contextlib.suppress(Exception):
                real.release(handle)
            raise
        return handle

    def release(handle):
        with contextlib.suppress(Exception):  # a record that cannot be removed must not keep the lock held
            kind, record = owner.read_owner(directory, instance)
            if kind == owner.VALID and (record["launch"], record["pid"]) == (launch, os.getpid()):
                owner.remove_owner(directory)
        real.release(handle)

    engine.instance_lock = SimpleNamespace(acquire=acquire, release=release)
    return engine


def _stop_itself(signum, frame):
    # So the engine's own ``finally`` runs: it releases the lock and removes its record.
    raise SystemExit(0)


def _watch(directory, instance, launch):
    while True:
        time.sleep(WATCH_SECONDS)
        try:
            kind, request = owner.read_stop(directory, instance)
            if kind != owner.VALID or (request["launch"], request["pid"]) != (launch, os.getpid()):
                continue
            birth = own_birth()
        except Exception:
            continue
        if request["birth"] != birth.identity:
            continue
        with contextlib.suppress(Exception):
            owner.remove_stop(directory)
        with contextlib.suppress(NotThisProcess, ProcessLookupError, ObservationUnavailable):
            terminate_self(birth)
            return


def _hold_launch_pipe():
    with contextlib.suppress(OSError):
        if stat.S_ISFIFO(os.fstat(0).st_mode):
            os.write(0, b"1")
            os.dup(0)  # not inheritable; closes when this process ends
            empty = os.open(os.devnull, os.O_RDONLY)
            os.dup2(empty, 0)
            os.close(empty)


def main(argv=None):
    arguments = list(sys.argv[1:] if argv is None else argv)
    if len(arguments) != 1 or not arguments[0]:
        raise SystemExit(2)
    launch = arguments[0]
    _hold_launch_pipe()
    # <instance>/private/extensions/mail/engine.sqlite3
    database = Path(os.environ.get("EMAIL_DATABASE", ""))
    if not database.is_absolute():
        raise SystemExit(2)
    directory = database.expanduser().resolve().parent
    if len(directory.parents) < 3:
        raise SystemExit(2)
    instance = str(directory.parents[2])
    try:
        directory = files.private_directory(directory)
        engine = _install(directory, instance, launch)
    except Exception:
        raise SystemExit(1) from None
    signal.signal(signal.SIGTERM, _stop_itself)
    threading.Thread(target=_watch, args=(directory, instance, launch), name="mail-engine-stop", daemon=True).start()
    return engine.main()


if __name__ == "__main__":
    raise SystemExit(main())
