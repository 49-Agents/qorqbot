from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
import subprocess
from time import monotonic

from qorqut_operations.contracts import DomainError
from qorqut_operations.storage.quiescence import QuiescenceProof

_BROKER_SOCKET = "qorqut"
_NOBODY = re.compile(r"(no server running on /[^\r\n]+|error connecting to /[^\r\n]+ \(No such file or directory\))\n?",
                     re.IGNORECASE)


@dataclass(frozen=True)
class CommandResult:
    returncode: int
    output: str


def _not_quiescent(message, **options):
    return DomainError("recovery_not_quiescent", message, **options)


def _command(arguments, *, timeout):
    try:
        done = subprocess.run(arguments, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
                              check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise _not_quiescent("Legacy writer inventory is unavailable", retryable=True) from error
    return CommandResult(done.returncode, (done.stdout or "") + (done.stderr or ""))


def _bounded(timeout):
    if type(timeout) is not int or not 1 <= timeout <= 600:
        raise ValueError("Host writer timeout must be bounded")


class HostTerminalWriters:
    """``executable`` can be a callable, asked at each inventory; ``None`` from it means no tmux and so no session."""

    def __init__(self, executable: str | Path, *, command_runner=_command):
        self._executable, self.command_runner = executable, command_runner
        self.sockets = (_BROKER_SOCKET, "bazarlyk")

    @property
    def executable(self):
        value = self._executable() if callable(self._executable) else self._executable
        return str(value) if value else None

    def _occupied(self, socket, timeout):
        # ``list-sessions`` starts no server.
        found = self.command_runner((self.executable, "-L", socket, "-f", "/dev/null", "list-sessions", "-F",
                                     "#{session_id}\t#{session_name}"), timeout=timeout)
        if not isinstance(found, CommandResult):
            raise _not_quiescent("Terminal socket inventory is invalid")
        if found.returncode == 0:
            sessions = found.output.splitlines()
            if not all(re.fullmatch(r"\$[0-9]+\t[^\t\0]+", session) for session in sessions):
                raise _not_quiescent("Terminal socket inventory is malformed")
            return bool(sessions)
        if found.returncode == 1 and _NOBODY.fullmatch(found.output):
            return False
        raise _not_quiescent("Terminal socket inventory is unavailable", retryable=True)

    def inventory_and_freeze(self, *, timeout: int):
        _bounded(timeout)
        if self.executable is not None and any(self._occupied(socket, timeout) for socket in self.sockets):
            raise _not_quiescent("Live host terminal sessions require explicit drain", details={"open_session": "terminal"})
        return QuiescenceProof("registered_host_terminals", "frozen")

    def thaw(self):
        pass


class ManagedHostWriters:
    """``root`` can be a callable."""

    def __init__(self, root, inspect=None):
        self._root, self._inspect = root, inspect

    def running(self):
        root = Path(self._root() if callable(self._root) else self._root)
        if not root.is_dir():
            return []
        inspect = self._inspect
        if inspect is None:
            from qorqut.managed_runtime.launcher import inspect_host as inspect
        folders = [path for path in sorted(root.iterdir()) if path.is_dir() and not path.is_symlink()]
        try:
            return [folder.name for folder in folders if inspect(folder).status != "absent"]
        except Exception as error:
            raise _not_quiescent("Managed session inventory is unavailable", retryable=True) from error

    def inventory_and_freeze(self, *, timeout: int):
        _bounded(timeout)
        if self.running():
            raise _not_quiescent("Live managed agent sessions require explicit close", retryable=True,
                                 details={"open_session": "agent"})
        return QuiescenceProof("registered_managed_hosts", "frozen")

    def thaw(self):
        pass


class ModeHostWriters:
    def __init__(self, managed, terminals, paths):
        self.managed, self.terminals, self.paths = managed, terminals, paths

    def inventory_and_freeze(self, *, timeout: int):
        from qorqut.managed_runtime import mode
        if not mode.is_terminal(self.paths):
            return self.managed.inventory_and_freeze(timeout=timeout)
        _bounded(timeout)
        deadline = monotonic() + timeout
        for writers in (self.terminals, self.managed):
            left = deadline - monotonic()
            if left <= 0:
                raise TimeoutError("legacy writer inventory deadline elapsed")
            writers.inventory_and_freeze(timeout=max(1, min(20, int(left))))
        return QuiescenceProof("registered_host_terminals", "frozen")

    def thaw(self):
        self.managed.thaw()
        self.terminals.thaw()
