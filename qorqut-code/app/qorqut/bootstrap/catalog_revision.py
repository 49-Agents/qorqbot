from contextlib import contextmanager, suppress
import json
import os
from pathlib import Path
import re
import selectors
import subprocess
import sys
import time

from qorqut_operations.contracts import DomainError

_MAX_LINE = 4096
_CHILD = ("import json,sys; sys.path[:0]=json.loads(sys.argv[1]); "
          "from qorqut.bootstrap import catalog_revision as observer; ")


def _pending(message="The authored revision check is unavailable or still pending"):
    return DomainError("bootstrap_pending", message, retryable=True)


def _open(paths):
    from qorqut_agentic import AgenticLayer
    return AgenticLayer.open(paths.agentic_root, paths.agentic_runtime, attribution_source="host_authenticated")


def _paths(root):
    from qorqut.instance_paths import InstancePaths
    return InstancePaths(Path(root), {})


def _checked(result):
    revision = result["catalog_revision"]
    if result["recovery_required"] or not isinstance(revision, str) or not revision:
        raise ValueError("Catalogue revision is unavailable")
    return revision


def _read(root, timeout):
    """The verified revision, read under the installed binding's authoring lock."""
    from qorqut.agentic.installation import _validated_installed_binding
    paths = _paths(root)
    with _validated_installed_binding(paths, timeout=max(0, timeout)) as record:
        layer = _open(paths)
        if layer.instance_id != record["instance_id"]:
            raise ValueError("Wrong agentic module instance")
        result = layer.catalog.revision()
    return _checked(result)


def _hint(root):
    """An unverified revision for scheduling only, never for delivering context."""
    return _checked(_open(_paths(root)).catalog.revision())


def _serve(root):
    """Answer one JSON request per input line; only imported modules survive between requests."""
    while True:
        line = sys.stdin.buffer.readline(_MAX_LINE + 1)
        if len(line) > _MAX_LINE or not line.endswith(b"\n"):
            return
        try:
            request = json.loads(line)
            if (set(request) != {"timeout", "kind"} or request["kind"] not in ("hint", "verified")
                    or not isinstance(request["timeout"], (float, int)) or isinstance(request["timeout"], bool)):
                raise ValueError("invalid request")
            response = {"revision": _hint(root) if request["kind"] == "hint"
                        else _read(root, max(0, request["timeout"]))}
        except Exception:
            response = {"error": "unavailable"}
        sys.stdout.write(json.dumps(response, separators=(",", ":")) + "\n")
        sys.stdout.flush()


def observe(root, timeout):
    if timeout <= 0:
        raise _pending("The authored revision check is pending")
    code = _CHILD + "print(json.dumps(observer._read(sys.argv[2],float(sys.argv[3]))))"
    try:
        result = subprocess.run([sys.executable, "-I", "-c", code, json.dumps(sys.path), str(root), str(timeout)],
                                capture_output=True, text=True, timeout=timeout, check=True)
        revision = json.loads(result.stdout)
        if not isinstance(revision, str) or not revision:
            raise ValueError("Invalid catalogue revision")
        return revision
    except (subprocess.SubprocessError, OSError, ValueError) as exc:
        raise _pending() from exc


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate revision observer key")
    return result


class _Observer:
    def __init__(self, process, deadline):
        self.process, self.deadline, self.buffer = process, deadline, bytearray()

    def observe(self):
        return self._request("verified")

    def hint(self):
        return self._request("hint")

    def _request(self, kind):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise _pending("The authored revision check is pending")
        outgoing = memoryview(json.dumps({"timeout": remaining, "kind": kind}, separators=(",", ":")).encode() + b"\n")
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(self.process.stdout, selectors.EVENT_READ)
                selector.register(self.process.stdin, selectors.EVENT_WRITE)
                while True:
                    remaining = self.deadline - time.monotonic()
                    events = selector.select(remaining) if remaining > 0 else None
                    if not events:
                        raise TimeoutError("revision observer deadline")
                    for key, _ in events:
                        if key.fileobj is self.process.stdin:
                            outgoing = outgoing[os.write(key.fd, outgoing):]
                            if not outgoing:
                                selector.unregister(self.process.stdin)
                            continue
                        data = os.read(key.fd, _MAX_LINE + 1)
                        if not data:
                            raise ValueError("revision observer closed")
                        self.buffer.extend(data)
                        if len(self.buffer) > _MAX_LINE:
                            raise ValueError("revision observer output is too large")
                        if b"\n" in self.buffer:
                            return self._answer()
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            raise _pending() from exc

    def _answer(self):
        line, _, extra = self.buffer.partition(b"\n")
        if extra:
            raise ValueError("unexpected revision observer output")
        self.buffer.clear()
        response = json.loads(line, object_pairs_hook=_unique)
        if (not isinstance(response, dict) or set(response) != {"revision"}
                or not isinstance(response["revision"], str) or not re.fullmatch("[0-9a-f]{64}", response["revision"])):
            raise ValueError("invalid revision observer response")
        if time.monotonic() >= self.deadline:
            raise TimeoutError("revision observer deadline")
        return response["revision"]


def _reap(process):
    for stream in (process.stdin, process.stdout):
        if stream is not None:
            stream.close()
    if process.poll() is None:
        with suppress(ProcessLookupError):
            process.terminate()
        try:
            process.wait(timeout=.1)
        except subprocess.TimeoutExpired:
            with suppress(ProcessLookupError):
                process.kill()
    try:
        process.wait(timeout=.2)
    except subprocess.TimeoutExpired as exc:
        raise _pending("The revision observer could not be reaped") from exc


@contextmanager
def open_observer(root, deadline):
    """One child process for this hook, with ``hint()`` and ``observe()`` until ``deadline`` (monotonic seconds)."""
    if deadline <= time.monotonic():
        raise _pending("The authored revision check is pending")
    process = None
    try:
        process = subprocess.Popen(
            [sys.executable, "-I", "-c", _CHILD + "observer._serve(sys.argv[2])", json.dumps(sys.path), str(root)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)
        os.set_blocking(process.stdin.fileno(), False)
        os.set_blocking(process.stdout.fileno(), False)
        yield _Observer(process, deadline)
    except OSError as exc:
        raise _pending() from exc
    finally:
        if process is not None:
            _reap(process)
