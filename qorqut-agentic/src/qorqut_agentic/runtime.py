from __future__ import annotations

import math
import os
import selectors
import subprocess
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Mapping, Protocol

from qorqut_system import processes as _processes

from .util import ensure, is_int


@dataclass(frozen=True)
class ExecutionRequest:
    invocation_id: str
    runtime_alias: str
    code_path: str  # absolute
    package_dir: str  # staged copy of the code and its resources
    work_dir: str  # empty, for this invocation alone
    stdin: bytes
    timeout_seconds: float
    max_output_bytes: int
    max_stderr_bytes: int


@dataclass
class ExecutionResult:
    outcome: str  # exited, timeout, output_overflow or spawn_failed
    exit_code: int | None = None
    stdout: bytes = b""
    stderr: bytes = b""
    stderr_truncated: bool = False
    message: str | None = None
    limits: dict[str, Any] = field(default_factory=dict)  # as enforced


class ToolRuntime(Protocol):
    def execute(self, request: ExecutionRequest) -> ExecutionResult: ...


def _kill_group(pid):
    try:
        _processes.kill_process_group(pid)
    except (ProcessLookupError, PermissionError):
        pass


def _is_environment(env):
    return isinstance(env, Mapping) and all(
        isinstance(name, str) and name and not {"=", "\0"} & set(name) and isinstance(value, str) and "\0" not in value
        for name, value in env.items())


class LocalProcessRuntime:
    """Runs tools with the caller's privileges: it bounds time, output and environment and is no sandbox."""

    def __init__(self, interpreters: Mapping[str, str], *, env: Mapping[str, str] | None = None,
                 max_timeout_seconds: float = 60.0, max_output_bytes: int = 1048576,
                 max_stderr_bytes: int = 65536) -> None:
        ensure(isinstance(interpreters, Mapping) and interpreters, "LocalProcessRuntime needs at least one interpreter")
        for alias, path in interpreters.items():
            ensure(isinstance(path, str) and os.path.isabs(path),
                   f"interpreter for alias {alias!r} must be an absolute path", alias=alias)
            ensure(os.path.isfile(path) and os.access(path, os.X_OK),
                   f"interpreter for alias {alias!r} is not an executable file: {path}", alias=alias, path=path)
        ensure(isinstance(max_timeout_seconds, (int, float)) and not isinstance(max_timeout_seconds, bool)
               and 0 < max_timeout_seconds < math.inf and is_int(max_output_bytes, 1) and is_int(max_stderr_bytes, 0),
               "runtime limits must be positive")
        ensure(env is None or _is_environment(env), "env must map environment names to strings without NULs")
        self.interpreters = dict(interpreters)
        self.env = dict(env or {})
        self.max_timeout_seconds = float(max_timeout_seconds)
        self.max_output_bytes = int(max_output_bytes)
        self.max_stderr_bytes = int(max_stderr_bytes)

    def execute(self, request: ExecutionRequest) -> ExecutionResult:
        limits = {"timeout_seconds": min(float(request.timeout_seconds), self.max_timeout_seconds),
                  "max_output_bytes": min(request.max_output_bytes, self.max_output_bytes),
                  "max_stderr_bytes": min(request.max_stderr_bytes, self.max_stderr_bytes)}
        interpreter = self.interpreters.get(request.runtime_alias)
        if interpreter is None:
            return ExecutionResult("spawn_failed", limits=limits,
                                   message=f"this runtime does not serve alias {request.runtime_alias!r}")
        try:
            process = _processes.start_in_background(
                [interpreter, request.code_path], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                cwd=request.work_dir, shell=False, close_fds=True,
                env={**self.env, "QORQUT_AGENTIC_PACKAGE_DIR": request.package_dir,
                     "QORQUT_AGENTIC_SCRATCH_DIR": request.work_dir})
        except OSError as exc:
            return ExecutionResult("spawn_failed", message=f"could not start the interpreter: {exc}", limits=limits)

        def feed() -> None:
            try:
                process.stdin.write(request.stdin)
                process.stdin.close()
            except (OSError, ValueError):
                pass

        feeder = threading.Thread(target=feed, daemon=True)
        feeder.start()
        kept = {process.stdout: bytearray(), process.stderr: bytearray()}
        room = {process.stdout: limits["max_output_bytes"], process.stderr: limits["max_stderr_bytes"]}
        overflowed = set()
        result = ExecutionResult("timeout", limits=limits)
        exited_at = None
        with selectors.DefaultSelector() as selector:
            for stream in kept:
                os.set_blocking(stream.fileno(), False)
                selector.register(stream, selectors.EVENT_READ)
            deadline = time.monotonic() + limits["timeout_seconds"]
            try:
                while (now := time.monotonic()) < deadline:
                    if exited_at is None and process.poll() is not None:
                        exited_at = now
                        _kill_group(process.pid)  # what the tool left behind would hold the pipes open
                    if exited_at is not None and (not selector.get_map() or now - exited_at > 1):
                        result.outcome = "exited"
                        if selector.get_map():
                            result.message = "a descendant process kept the output pipes open after the tool exited"
                        break
                    for key, _ in selector.select(min(0.05, max(deadline - now, 0.001))):
                        stream = key.fileobj
                        try:
                            chunk = os.read(key.fd, 65536)
                        except BlockingIOError:
                            continue
                        if not chunk:
                            selector.unregister(stream)
                        kept[stream] += chunk[:room[stream]]
                        if len(chunk) > room[stream]:
                            overflowed.add(stream)
                        room[stream] -= min(len(chunk), room[stream])
                    if overflowed:
                        result.outcome = "output_overflow"
                        break
            finally:
                if result.outcome != "exited":
                    _kill_group(process.pid)
                for stream in kept:
                    try:
                        stream.close()
                    except OSError:
                        pass
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                feeder.join(timeout=1)
        result.stdout, result.stderr = map(bytes, kept.values())
        result.stderr_truncated = process.stderr in overflowed
        if result.outcome == "exited":
            result.exit_code = process.returncode
        return result
