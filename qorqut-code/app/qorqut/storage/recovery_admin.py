from __future__ import annotations

import argparse
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
import json
from pathlib import Path
import re
import stat
import threading
from typing import Any, Callable

from qorqut_agentic.behavior.tool_help import text as instruction_text
from qorqut_operations.contracts import DomainError
from qorqut_operations.storage import safe_io
from qorqut_system import channel, private_files
from qorqut_system.errors import PathChanged, UnsafePath

from qorqut.posix_files import require_descriptor_socket_paths

# Absolute, because this file also runs by its path, where it has no package.
from qorqut.storage.full_recovery import GENERATION_TAG, FullRecoveryStore, ResticBinary, absolute, overlap, require_context
from qorqut.storage.recovery import require_uuid

_MAX_REQUEST = 4096
_MAX_RESPONSE = 4 * 1024 * 1024    # the list of every backup that the longest retention keeps
_SOCKET_MODE = 0o600


def _misconfigured(message="Recovery administration configuration is invalid"):
    return DomainError("invalid_configuration", message)


def _path(value):
    if not isinstance(value, str) or not value or "\0" in value or not Path(value).is_absolute() or ".." in Path(value).parts:
        raise _misconfigured()
    return absolute(value)


def _integer(value, lower, upper):
    if type(value) is not int or not lower <= value <= upper:
        raise _misconfigured()
    return value


def _fields(value, *names):
    if not isinstance(value, dict) or set(value) != set(names):
        raise _misconfigured()
    return value


def _require_private_parent(descriptor: int):
    info = private_files.stat_folder(descriptor)
    if not stat.S_ISDIR(info.st_mode) or not private_files.is_private(info):
        raise _misconfigured("Recovery socket directory must be private")


@contextmanager
def _socket_folder(config):
    with safe_io.directory(config.socket_path.parent) as descriptor:
        _require_private_parent(descriptor)
        yield descriptor


@dataclass(frozen=True)
class RecoveryAdminConfig:
    paths: object
    socket_path: Path
    repository: Path
    password_file: Path
    authority_staging: Path
    restic_executable: Path
    restic_sha256: str
    daily: int
    weekly: int
    command_timeout_seconds: int
    owner_uid: int
    initialize_repository: bool = False

    @classmethod
    def load(cls, config_path: Path | str, *, paths):
        root, source = absolute(paths.operations), absolute(config_path)
        if source.is_relative_to(root):
            raise _misconfigured("Recovery administration configuration must be outside project mounts")
        raw = safe_io.read_bytes(source, limit=16 * 1024, private=True)
        try:
            value = json.loads(raw.decode())
        except ValueError as error:
            raise _misconfigured() from error
        places = ("socket_path", "repository", "password_file", "authority_staging")
        _fields(value, "schema_version", "operations_root", *places, "restic", "retention", "owner_uid", "initialize_repository")
        restic = _fields(value["restic"], "executable", "sha256", "command_timeout_seconds")
        retention = _fields(value["retention"], "daily", "weekly")
        if (value["schema_version"] != 1 or _path(value["operations_root"]) != root or not isinstance(restic["sha256"], str)
                or not re.fullmatch("[0-9a-f]{64}", restic["sha256"]) or type(value["initialize_repository"]) is not bool):
            raise _misconfigured()
        config = cls(paths, *(_path(value[name]) for name in places), _path(restic["executable"]), restic["sha256"],
                     *(_integer(retention[name], 1, 3650) for name in ("daily", "weekly")),
                     _integer(restic["command_timeout_seconds"], 1, 3600), _integer(value["owner_uid"], 0, 2 ** 31 - 1),
                     value["initialize_repository"])
        config.validate()
        return config

    @property
    def operations_root(self):
        return absolute(self.paths.operations)

    def validate(self):
        places = (self.socket_path, self.repository, self.password_file, self.authority_staging)
        if any(path.is_relative_to(self.operations_root) for path in (*places, self.restic_executable)):
            raise _misconfigured("Recovery administration paths must be outside project mounts")
        if any(overlap(path, other) for index, path in enumerate(places) for other in places[index + 1:]):
            raise _misconfigured("Recovery administration paths must not overlap")
        if self.socket_path.name in ("", ".."):
            raise _misconfigured()


def configured_store(database, config: RecoveryAdminConfig, *, extensions):
    return FullRecoveryStore(
        database, config.paths, extensions=extensions, repository=config.repository, password_file=config.password_file,
        authority_staging=config.authority_staging, restic=ResticBinary(config.restic_executable, config.restic_sha256),
        initialize_repository=config.initialize_repository, command_timeout_seconds=config.command_timeout_seconds)


def stored_generations(store: FullRecoveryStore):
    rows = []
    for snapshot in store.restic.snapshots():
        if isinstance(snapshot, dict) and isinstance(snapshot.get("short_id"), str):
            created = snapshot.get("time", "")
            rows += [{"generation_id": tag.removeprefix(GENERATION_TAG), "snapshot_id": snapshot["short_id"],
                      "created_at": created if isinstance(created, str) else ""}
                     for tag in snapshot.get("tags", []) if isinstance(tag, str) and tag.startswith(GENERATION_TAG)][:1]
    return sorted(rows, key=lambda row: (row["created_at"], row["generation_id"]), reverse=True)


def _encoded(message):
    return json.dumps(message, separators=(",", ":"), sort_keys=True).encode() + b"\n"


def _receive(connection, limit):
    """``ValueError`` for anything but one line with a JSON object."""
    data, part = bytearray(), b""
    while len(data) <= limit and b"\n" not in part and (part := connection.recv(min(1024, limit + 1 - len(data)))):
        data += part
    if len(data) > limit or data.find(b"\n") != len(data) - 1:
        raise ValueError
    message = json.loads(data.decode())
    if not isinstance(message, dict):
        raise ValueError
    return message


def _require_timeout(timeout):
    if type(timeout) not in {int, float} or timeout <= 0:
        raise ValueError("timeout must be positive")


class RecoveryAdministration:
    """One request at a time, in the thread that ``start`` makes."""

    def __init__(self, database, config: RecoveryAdminConfig, quiescence_factory: Callable[[], AbstractContextManager], *,
                 extensions, background_worker=None):
        if not callable(quiescence_factory):
            raise TypeError("quiescence_factory must be callable")
        self.database, self.config, self.extensions = database, config, extensions
        self._quiescence_factory, self._background_worker = quiescence_factory, background_worker
        self._listener = self._thread = self._started_socket = self._store = None
        self._stop = threading.Event()

    def _build_store(self):
        return configured_store(self.database, self.config, extensions=self.extensions)

    def start(self):
        require_descriptor_socket_paths()
        if self._thread is not None:
            raise RuntimeError("Recovery administration is already started")
        self.config.validate()
        self._store = self._build_store()
        with _socket_folder(self.config) as folder:
            try:
                self._listener, self._started_socket = channel.listen_in_directory(
                    folder, self.config.socket_path.name, mode=_SOCKET_MODE, backlog=8, timeout=0.2)
            except FileExistsError as error:
                raise _misconfigured("Recovery socket path already exists") from error
            except PathChanged as error:
                raise _misconfigured("Recovery socket changed while being secured") from error
            except UnsafePath as error:
                raise _misconfigured("Recovery socket could not be secured") from error
        self._stop.clear()
        self._thread = threading.Thread(target=self._serve, name="recovery-administration", daemon=True)
        self._thread.start()

    def stop(self, *, timeout: float = 5.0):
        """``TimeoutError`` while an operation is at work; a later call can finish."""
        _require_timeout(timeout)
        thread = self._thread
        if thread is None:
            return
        self._stop.set()
        if self._listener is not None:
            self._listener.close()
        if thread is threading.current_thread():
            raise RuntimeError("Recovery administration cannot join its serving thread")
        thread.join(timeout)
        if thread.is_alive():
            raise TimeoutError("Recovery administration still has an in-flight operation")
        self._thread = self._listener = None
        started, self._started_socket = self._started_socket, None
        if started is not None:
            with _socket_folder(self.config) as folder:
                channel.remove_in_directory(folder, self.config.socket_path.name, started)

    def _serve(self):
        while not self._stop.is_set():
            try:
                connection, _ = self._listener.accept()
            except TimeoutError:
                continue
            except OSError:
                if self._stop.is_set():
                    return
                continue
            with connection:
                self._send(connection, self._answer(connection))

    def _send(self, connection, body):
        data = _encoded(body)
        if len(data) > _MAX_RESPONSE:
            data = _encoded({"ok": False, "code": "internal_error"})
        try:
            connection.sendall(data)
        except OSError:
            pass

    def _answer(self, connection):
        try:
            if not channel.check_caller(connection, uid=self.config.owner_uid):
                return {"ok": False, "code": "forbidden"}
            connection.settimeout(2.0)
            try:
                request = _receive(connection, _MAX_REQUEST)
            except ValueError as error:
                raise DomainError("validation_error", "Invalid recovery administration request") from error
            return {"ok": True, "result": self._dispatch(request)}
        except DomainError as error:
            return {"ok": False, "code": error.code}
        except Exception:
            return {"ok": False, "code": "internal_error"}

    def _dispatch(self, request):
        # The quiescence joins the background worker's thread, which could not join itself.
        worker = self._background_worker
        if worker is not None and (getattr(worker, "_thread", None) is threading.current_thread()
                                   or callable(getattr(worker, "is_worker_thread", None)) and worker.is_worker_thread()):
            raise DomainError("recovery_unavailable", "Recovery cannot run from its background worker")
        action = request.get("action")
        if request == {"action": "list"}:
            return {"snapshots": stored_generations(self._store)}
        if action not in {"create", "verify"} or set(request) != {"action", "generation_id"}:
            raise DomainError("validation_error", "Invalid recovery administration request")
        generation = require_uuid(request["generation_id"], "Generation")
        if action == "verify":
            result = self._store.verify(generation)
        else:
            quiescence = self._quiescence_factory()
            require_context(quiescence, "Recovery quiescence factory did not return a context manager")
            result = self._store.create(generation, quiescence=quiescence, daily=self.config.daily, weekly=self.config.weekly)
        return {key: result[key] for key in ("generation_id", "snapshot_id", "created_at", "state")
                if isinstance(result.get(key), str)}


def client_request(config: RecoveryAdminConfig, request: dict[str, Any], *, timeout: float = 5.0):
    require_descriptor_socket_paths()
    _require_timeout(timeout)
    data = _encoded(request)
    if len(data) > _MAX_REQUEST:
        raise DomainError("validation_error", "Recovery administration request is too large")
    try:
        with _socket_folder(config) as folder:
            try:
                client = channel.connect_in_directory(folder, config.socket_path.name, mode=_SOCKET_MODE, timeout=timeout)
            except UnsafePath as error:
                raise DomainError("recovery_unavailable", "Recovery administration socket is unavailable") from error
            with client:
                client.sendall(data)
                answer = _receive(client, _MAX_RESPONSE)
        if type(answer.get("ok")) is not bool:
            raise ValueError
    except OSError as error:
        raise DomainError("recovery_unavailable", "Recovery administration socket is unavailable", retryable=True) from error
    except ValueError as error:
        raise DomainError("recovery_unavailable", "Recovery administration returned an invalid response") from error
    return answer


def main(argv: list[str] | None = None):
    from qorqut.service.instance_arguments import add_instance_arguments, instance_paths_from_arguments
    parser = argparse.ArgumentParser(description=instruction_text("recovery-admin-local-encrypted-recovery-administration-client"))
    add_instance_arguments(parser)
    parser.add_argument("--config", required=True, help="private host recovery-admin JSON")
    parser.add_argument("--timeout", type=float, help="seconds to wait for the answer; by default long enough for the action")
    commands = parser.add_subparsers(dest="action", required=True)
    for name in ("create", "verify"):
        commands.add_parser(name).add_argument("generation_id")
    commands.add_parser("list")
    options = parser.parse_args(argv)
    config = RecoveryAdminConfig.load(options.config, paths=instance_paths_from_arguments(options, required=()))
    request = {"action": options.action}
    if options.action != "list":
        request["generation_id"] = options.generation_id
    # A backup or a check runs at most twelve restic commands, each within the configured limit.
    timeout = options.timeout or (30.0 if options.action == "list" else 12.0 * config.command_timeout_seconds)
    answer = client_request(config, request, timeout=timeout)
    print(json.dumps(answer, sort_keys=True))
    return 0 if answer["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
