from __future__ import annotations

import os
import subprocess
import threading
from pathlib import Path

from qorqut.private_files import require_private_directory
from qorqut_operations.contracts import DomainError
from qorqut_system import processes

from . import binding, privacy


def helper_home(instance: Path) -> tuple[Path, dict]:
    binding.make_private(instance)
    data = require_private_directory(binding.data_path(instance), create=True)
    temporary = require_private_directory(data / "tmp", create=True)
    return data, dict(os.environ, HOME=str(data), XDG_CONFIG_HOME=str(data / "config"),
                      XDG_CACHE_HOME=str(data / "cache"), XDG_DATA_HOME=str(data), TMPDIR=str(temporary))


def helper_command(instance: Path, program: str, data: Path, listen: str, *flags) -> list:
    return [program, "serve", "--data-dir", str(data), "--socket", listen, *flags,
            "--privacy-file", str(privacy.path(instance))]


def open_log(path: Path):
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
                         | getattr(os, "O_BINARY", 0), 0o600)
    return os.fdopen(descriptor, "ab", buffering=0)


def tail(path: Path, offset=0) -> bytes:
    """At most the last 4096 bytes after `offset`; empty when unreadable."""
    try:
        with open(path, "rb") as source:
            source.seek(max(offset, source.seek(0, os.SEEK_END) - 4096))
            return source.read()
    except OSError:
        return b""


class Receiver:
    """`ended(process, last_log_bytes)` is called from a watcher thread when the helper exits without `stop`."""

    def __init__(self, paths, *, popen=subprocess.Popen, ended=None):
        self.paths, self.popen, self.ended = paths, popen, ended
        self.process = self.log = None
        self.managed = False  # the running child serves the send socket

    def running(self) -> bool:
        return self.process is not None and self.process.poll() is None

    def reload(self) -> bool:
        return self.process is not None and processes.ask_to_reload(self.process)

    def _close_log(self):
        if self.log is not None:
            self.log.close()
            self.log = None

    def start(self):
        if self.running():
            return
        self.process = None
        self._close_log()
        root = self.paths.instance_root
        settings = binding.load_binding(root)
        if settings is None or not binding.linked(root):
            return  # dormant: nothing may contact WhatsApp
        from .__main__ import renew_helper
        settings = renew_helper(root, settings)
        ready, client = binding.launch(self.paths, {"agent_id": settings["agent_id"], "role": {"id": "ordubashy"},
                                                    "scope": {"kind": "ecosystem"}})
        if not ready or not ready["prepared"]:
            raise DomainError("operation_unavailable", "The installed WhatsApp receiver binary is unavailable")
        send = settings.get("managed_send") or binding.pending_send(settings, root)
        sockets = [settings["socket"], *([send["socket"]] if send else [])]
        if not all(map(binding.socket_fits, sockets)):
            raise DomainError("invalid_configuration", "This installation path is too long for WhatsApp's Unix sockets; use a shorter Qorqbot folder path")
        for path in sockets:
            require_private_directory(Path(path).parent, create=True)
        data, environment = helper_home(root)
        logs = require_private_directory(root / "logs" / "whatsapp", create=True)
        args = helper_command(root, client["command"], data, settings["socket"])
        if send:
            args += ["--managed-send-socket", send["socket"], "--managed-send-secret-file", send["secret_file"]]
        log_path = logs / "receiver.log"
        self.log = open_log(log_path)
        offset = log_path.stat().st_size
        try:
            self.process = self.popen(args, stdin=subprocess.DEVNULL, stdout=self.log, stderr=self.log,
                                      cwd=data, env=environment, start_new_session=True)
        except BaseException:
            self._close_log()
            raise
        self.managed = bool(send)
        threading.Thread(target=self._watch, args=(self.process, log_path, offset), name="whatsapp-receiver",
                         daemon=True).start()

    def _watch(self, process, log_path, offset):
        process.wait()
        if process is self.process and self.ended is not None:
            self.ended(process, tail(log_path, offset))

    def stop(self, timeout=5):
        process, self.process = self.process, None  # cleared first, so the watcher sees an asked-for end
        if process is not None:
            if process.poll() is None:
                process.terminate()
            try:
                process.wait(timeout=timeout)
            except subprocess.TimeoutExpired as problem:
                self.process = process
                raise TimeoutError("WhatsApp receiver did not exit; its writer is not quiescent") from problem
        self.managed = False
        self._close_log()
