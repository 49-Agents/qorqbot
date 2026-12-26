"""One optional receiver child, owned and stopped by this installation's lifetime."""
import os
from pathlib import Path
import subprocess
import threading

from qorqut.private_files import require_private_directory
from qorqut_operations.contracts import DomainError
from qorqut_system import processes
from . import binding, privacy


def helper_environment(data: Path, temporary: Path) -> dict:
    return dict(os.environ, HOME=str(data), XDG_CONFIG_HOME=str(data / "config"), XDG_CACHE_HOME=str(data / "cache"),
                XDG_DATA_HOME=str(data), TMPDIR=str(temporary))


def open_log(path: Path):
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
                         | getattr(os, "O_BINARY", 0), 0o600)
    return os.fdopen(descriptor, "ab", buffering=0)


class Receiver:
    """``ended(process, said)`` is called, on a thread of its own, when the helper exits without ``stop``; ``said`` is the
    end of what this run of it logged."""

    def __init__(self, paths, *, popen=subprocess.Popen, ended=None):
        self.paths, self.popen, self.ended = paths, popen, ended
        self.process = self.log = None
        self.managed = False   # whether the running child serves the managed-send socket

    def running(self) -> bool:
        return self.process is not None and self.process.poll() is None

    def reload(self) -> bool:
        """Ask the running helper to read the privacy rules again. Nothing happens while it is not running:
        the helper loads the file at its next start. A helper that exits in that moment is no error."""
        return self.process is not None and processes.ask_to_reload(self.process)

    def start(self):
        if self.running():
            return
        self.process = None
        if self.log is not None:
            self.log.close()
            self.log = None
        root = self.paths.instance_root
        settings = binding.load_binding(root)
        if settings is None or not binding.linked(root):
            return  # Dormant: not set up, or the phone is not linked yet. Nothing contacts WhatsApp.
        from .__main__ import renew_helper
        settings = renew_helper(root, settings)      # an update brings a newer helper than the copy made at linking
        ready, client = binding.launch(self.paths, {"agent_id": settings["agent_id"], "role": {"id": "ordubashy"},
                                                  "scope": {"kind": "ecosystem"}})
        if not ready or not ready["prepared"]:
            raise DomainError("operation_unavailable", "The installed WhatsApp receiver binary is unavailable")
        sockets = [settings["socket"]]
        send = settings.get("managed_send") or binding.pending_send(settings, root)
        if send:
            sockets.append(send["socket"])
        if not all(binding.socket_fits(path) for path in sockets):
            raise DomainError("invalid_configuration", "This installation path is too long for WhatsApp's Unix sockets; use a shorter Qorqbot folder path")
        for path in sockets:
            require_private_directory(Path(path).parent, create=True)
        binding.make_private(root)
        data = require_private_directory(binding.data_path(root), create=True)
        temporary = require_private_directory(data / "tmp", create=True)
        log_directory = require_private_directory(root / "logs" / "whatsapp", create=True)
        args = [client["command"], "serve", "--data-dir", str(data), "--socket", settings["socket"],
                "--privacy-file", str(privacy.path(root))]
        if send:
            args += ["--managed-send-socket", send["socket"], "--managed-send-secret-file", send["secret_file"]]
        log_path = log_directory / "receiver.log"
        self.log = open_log(log_path)
        offset = log_path.stat().st_size
        try:
            self.process = self.popen(args, stdin=subprocess.DEVNULL, stdout=self.log, stderr=self.log,
                                      cwd=data, env=helper_environment(data, temporary), start_new_session=True)
        except BaseException:
            self.log.close(); self.log = None
            raise
        self.managed = bool(send)
        threading.Thread(target=self._watch, args=(self.process, log_path, offset), name="whatsapp-receiver",
                         daemon=True).start()

    def _watch(self, process, log_path, offset):
        process.wait()
        if process is not self.process or self.ended is None:
            return      # stopped by ``stop``, or replaced
        try:
            with open(log_path, "rb") as source:
                size = source.seek(0, os.SEEK_END)
                source.seek(max(offset, size - 4096))
                said = source.read()
        except OSError:
            said = b""
        self.ended(process, said)

    def stop(self, timeout=5):
        process, self.process = self.process, None      # first, so its watcher knows this end was asked for
        if process is not None:
            if process.poll() is None:
                process.terminate()
            try:
                process.wait(timeout=timeout)
            except subprocess.TimeoutExpired as exc:
                self.process = process
                raise TimeoutError("WhatsApp receiver did not exit; its writer is not quiescent") from exc
        self.managed = False
        if self.log is not None:
            self.log.close(); self.log = None
