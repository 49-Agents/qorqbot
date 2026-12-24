"""How a supervised mail engine starts.

The supervisor runs ``python -m qorqut.mail_engine.entry <launch token>``. The entry is the only thing the child runs
before the engine's own main: it replaces ``instance_lock`` in ``engine_email.__main__`` with a small wrapper, so that the
engine itself writes the ownership record at the one moment it holds its database lock, and removes it when it lets go.
The record is written from ``os.fstat`` of the descriptor the engine itself locked, so it names exactly the lock file the
engine holds, never one the supervisor put there. An engine that cannot write the record releases its lock and exits
before it serves; an entry that cannot install the wrapper refuses to start.

A daemon watcher notices a stop request (``stop.json``) that names this launch, this instance, this process and its exact
birth, and asks the engine's own process to end. Only a request that matches all of them is acted on; anything else is
left alone. The signal handler turns that request into an ordinary shutdown, so the engine takes its own ``finally``
path: it releases the lock and removes its record instead of dying under the default disposition.

The standard input is the write end of a pipe that the supervisor watches: it closes when every process of this launch has
ended. The entry says once through it that the engine has it, keeps it where no program the engine starts can inherit it, and
leaves the engine an empty standard input.

Nothing here logs: no token, no path, no process identity. The file is kept free of process-table reads, platform checks
and process-group signals; it only patches the engine's lock handling around the engine's own main.
"""
from __future__ import annotations

import os
from pathlib import Path
import signal
import stat
import sys
import threading

from qorqut_system.supervised_process import NotThisProcess, ObservationUnavailable, own_birth, terminate_self

from . import owner

WATCH_SECONDS = 0.2


def _release(real_release, handle, *, directory, instance, launch):
    """Remove our own record, then let the lock go.

    Only a record that names this launch and this process is ours; anything else stays as evidence.
    """
    try:
        kind, record = owner.read_owner(directory, instance)
        if kind == owner.VALID and record["launch"] == launch and record["pid"] == os.getpid():
            owner.remove_owner(directory)
    except Exception:  # noqa: BLE001 - a record that cannot be removed must not keep the lock held
        pass
    real_release(handle)


def _install(directory, instance, launch):
    """Replace ``instance_lock`` in the engine's main module with a recording wrapper, and return that module.

    The wrapper writes the ownership record from the descriptor the engine acquired, before the engine serves. If
    anything at all goes wrong while recording, the lock is released and the process exits; the engine never serves
    without a record. The real lock module is taken before the name is replaced, so the wrapper never calls itself.
    """
    try:
        import engine_email.__main__ as engine_main

        real = engine_main.instance_lock

        class Recording:
            """Stands where ``engine_email.instance_lock`` stands."""

            @staticmethod
            def acquire(path):
                handle = real.acquire(path)
                try:
                    status = os.fstat(handle)
                    record = owner.owner_record(
                        instance=instance,
                        launch=launch,
                        pid=os.getpid(),
                        birth=own_birth().identity,
                        lock_name=os.path.basename(str(path)),
                        lock_identity=(status.st_dev, status.st_ino),
                    )
                    owner.write_owner(directory, record)
                except BaseException:
                    try:
                        real.release(handle)
                    except Exception:  # noqa: BLE001 - the lock is released by the exit either way
                        pass
                    raise
                return handle

            @staticmethod
            def release(handle):
                _release(real.release, handle, directory=directory, instance=instance, launch=launch)

        engine_main.instance_lock = Recording
    except Exception:  # noqa: BLE001 - an engine that cannot record its ownership must not serve
        raise SystemExit(1) from None
    return engine_main


def _stop_itself(signum, frame):
    """Turn a termination signal into the engine's ordinary shutdown, so its ``finally`` still runs."""
    raise SystemExit(0)


def _watch(directory, instance, launch):
    """Ask this process to end when a stop request names it exactly.

    The request must name this instance, this launch, this process and its exact birth. A request that does not match
    all of them is not ours and is never touched. A request that matches is withdrawn and acted on once.
    """
    pause = threading.Event()
    while True:
        pause.wait(WATCH_SECONDS)
        try:
            kind, request = owner.read_stop(directory, instance)
        except Exception:  # noqa: BLE001 - an unreadable request is no request
            continue
        if kind != owner.VALID or request["launch"] != launch or request["pid"] != os.getpid():
            continue
        try:
            birth = own_birth()
        except (NotThisProcess, ProcessLookupError, ObservationUnavailable):
            continue
        if request["birth"] != birth.identity:
            continue
        try:
            owner.remove_stop(directory)
        except Exception:  # noqa: BLE001 - the writer removes it too; acting on it matters more
            pass
        try:
            terminate_self(birth)
        except (NotThisProcess, ProcessLookupError, ObservationUnavailable):
            continue
        return


def _hold_launch_pipe():
    """Tell the supervisor that this process has the pipe, and keep it to this process alone. An entry that was started
    without the pipe runs all the same; the supervisor then cannot confirm its end by the pipe."""
    try:
        if not stat.S_ISFIFO(os.fstat(0).st_mode):
            return
        os.write(0, b"1")
        os.dup(0)                       # a copy that is never inherited; it closes when this process ends
        empty = os.open(os.devnull, os.O_RDONLY)
        os.dup2(empty, 0)
        os.close(empty)
    except OSError:
        pass


def _places():
    """The mail directory and the instance root, from the one setting the child receives.

    ``EMAIL_DATABASE`` is ``<instance>/private/extensions/mail/engine.sqlite3``. The engine resolves that path too, and
    the supervisor compares the instance root resolved, so both name the same directory. A missing or relative setting
    means we cannot tell where the record belongs: exit before the engine takes its lock, without logging.
    """
    value = os.environ.get("EMAIL_DATABASE", "")
    if not value:
        raise SystemExit(2)
    path = Path(value)
    if not path.is_absolute():
        raise SystemExit(2)
    directory = path.expanduser().resolve().parent
    if len(directory.parents) < 3:
        raise SystemExit(2)
    return directory, str(directory.parents[2])


def main(argv=None):
    """Install the record and the stop watcher, then run the engine's own main."""
    arguments = list(sys.argv[1:] if argv is None else argv)
    if len(arguments) != 1 or not arguments[0]:
        raise SystemExit(2)
    launch = arguments[0]
    _hold_launch_pipe()

    from . import files

    directory, instance = _places()
    try:
        directory = files.private_directory(directory)
    except Exception:  # noqa: BLE001 - the record has no safe place to live, so the engine must not serve
        raise SystemExit(1) from None
    engine_main = _install(directory, instance, launch)
    signal.signal(signal.SIGTERM, _stop_itself)
    threading.Thread(target=_watch, args=(directory, instance, launch), name="mail-engine-stop", daemon=True).start()
    return engine_main.main()


if __name__ == "__main__":
    raise SystemExit(main())