from __future__ import annotations

from contextlib import nullcontext
import hashlib
import json
import os
from pathlib import Path
import socket
import time
import uuid

from qorqut_operations.errors import DomainError
from qorqut_system import locks
from qorqut.installation import installation_config
from .client import path_has_symlink, write_json_private
from .recovery import locked

HOOK_WAIT = 15.0  # seconds, as client.BOOTSTRAP_TIMEOUT
CONTEXT_MAX_AGE = 24 * 3600  # seconds; older slots go unless a live owner has not consumed them
IDENTITY = ("registration_id", "session_id", "owner", "runtime")


def same(left, right):
    return all(left.get(key) == right.get(key) for key in IDENTITY)


def _identity(item):
    return {key: item[key] for key in IDENTITY}


def read(path):
    if path_has_symlink(path):
        raise OSError("Bootstrap handoff cannot follow symlinks")
    try:
        value = json.loads(path.read_text())
    except FileNotFoundError:
        return {}
    return value if isinstance(value, dict) else {}


def host_lock(root):
    return root / "state" / f"supervisor-{socket.gethostname()}.lock"


def running(root):
    path = host_lock(root)
    try:
        handle = locks.open_lock(path.parent, path.name, create=False, write=True)
    except FileNotFoundError:
        return False
    try:
        handle.acquire(wait=False)
        return False
    except BlockingIOError:
        return True
    finally:
        handle.close()


def result_path(root, item):
    session = hashlib.sha256(item["session_id"].encode()).hexdigest()
    return root / "state/agent-context" / f"{item['registration_id']}-{session}.json"


def pending_path(root, item):
    return root / "state/agent-recovery" / f"{item['registration_id']}-{item['session_id']}.json"


def _usable(saved, body):
    return (body.get("event") == "prompt" or bool((saved.get("response") or {}).get("mandatory_context"))
            or bool(saved.get("error")))


def _current(pending, saved):
    """No other request has been queued since this result."""
    return not pending.get("request_id") or pending.get("request_id") == saved.get("request_id")


def _unchanged(saved, body):
    """A prompt may reuse an already consumed result of the same configuration for 30 seconds."""
    return (body.get("event") == "prompt" and not saved.get("error")
            and body.get("last_effective_config_id") == (saved.get("response") or {}).get("effective_config_id")
            and 0 <= time.time() - saved.get("published_at", 0) < 30)


def offer(root, registration_path, registration, native, body, revision=None, reuse=True):
    """Queue a request unless a result or a request in flight already serves this identity and revision."""
    result, pending = result_path(root, native), pending_path(root, native)
    with locked(registration, native["session_id"]):
        saved, item = read(result), read(pending)
        saved_revision = (saved.get("catalog_revision") if saved.get("error")
                          else (saved.get("response") or {}).get("agentic_catalog_revision"))
        if (same(saved, native) and _usable(saved, body) and (revision is None or saved_revision == revision)
                and _current(item, saved)
                and (not saved.get("consumed") or reuse and revision is not None and _unchanged(saved, body))):
            return result
        if not (same(item, native) and item.get("request_id") and item.get("request_id") != saved.get("request_id")
                and (revision is None or item.get("catalog_revision") == revision)):
            write_json_private(pending, {**native, "registration_path": str(registration_path),
                "request_id": str(uuid.uuid4()), "bootstrap_body": dict(body), "catalog_revision": revision})
    return result


def request(registration_path, registration, native, body, *, reuse=True):
    """``(response, slot item)`` through the host worker, or None when there is none. Without ``reuse`` a result
    that another input already consumed does not answer this one."""
    config = installation_config()
    if not native or not config or not running(Path(config["root"])):
        return None
    from .catalog_revision import open_observer
    root = Path(config["root"])
    deadline = time.monotonic() + HOOK_WAIT
    with open_observer(root, deadline) as observer:
        # The hint only schedules a refresh; every delivery needs a full observation of the same revision.
        revision = observer.hint()
        result = offer(root, registration_path, registration, native, body, revision, reuse)
        while True:
            saved = read(result)
            response = saved.get("response") or {}
            pending = read(pending_path(root, native))
            consumed = saved.get("consumed")
            if (same(saved, native) and _usable(saved, body) and response.get("agentic_catalog_revision") == revision
                    and _current(pending, saved) and (not consumed or reuse and _unchanged(saved, body))):
                current = observer.observe()
                if current != revision:
                    revision = current
                    offer(root, registration_path, registration, native, body, revision, reuse)
                    continue
                if not consumed:
                    return response, saved
                return ({**response, "refresh_required": False},
                        {**native, "registration_path": str(registration_path), "deferred": True})
            if (same(saved, native) and saved.get("error") and not consumed
                    and saved.get("catalog_revision") == revision and _current(pending, saved)):
                consume(root, registration, saved)
                error = saved["error"]
                raise DomainError(error["code"], error["message"], retryable=error.get("retryable", False))
            if time.monotonic() >= deadline:
                raise DomainError("bootstrap_pending", "The helper is refreshing this session in the background",
                                  retryable=True)
            time.sleep(min(.025, max(0, deadline - time.monotonic())))


def publish(root, registration, item, *, response=None, error=None):
    if response:
        from qorqut.agents.context import MAX_CONTEXT_CHARACTERS
        context = response.get("mandatory_context")
        if isinstance(context, dict):
            context = context.get("rendered")
        if (not isinstance(response.get("effective_config_id"), str)
                or response.get("refresh_required") is not False and (
                    not isinstance(context, str) or not context.strip() or len(context) > MAX_CONTEXT_CHARACTERS)):
            response = None
            error = {"code": "invalid_bootstrap", "message": "Mandatory context is unavailable", "retryable": False}
    with locked(registration, item["session_id"]):
        if read(pending_path(root, item)).get("request_id") != item["request_id"]:
            return False
        write_json_private(result_path(root, item), {**_identity(item),
            "registration_path": item["registration_path"], "request_id": item["request_id"],
            "catalog_revision": item.get("catalog_revision"), "event": (item.get("bootstrap_body") or {}).get("event"),
            "response": response, "error": error, "consumed": False, "published_at": time.time()})
        return True


def discard_pending(path, item):
    """Delete the request only if no newer hook has replaced it."""
    from .client import load_registration
    registration = load_registration(Path(item["registration_path"]))
    with locked(registration, item["session_id"]):
        current = read(path)
        if same(current, item) and current.get("request_id") == item.get("request_id"):
            path.unlink(missing_ok=True)
            return True
    return False


def consume(root, registration, item):
    with locked(registration, item["session_id"]):
        path = result_path(root, item)
        saved = read(path)
        if same(saved, item) and saved.get("request_id") == item["request_id"]:
            write_json_private(path, {**saved, "consumed": True})


def queue(registration, item, route, body):
    """Keep the latest follow-up per session and route until the worker delivers it."""
    config = installation_config()
    if not config:
        return False
    root = Path(config["root"])
    name = f"{result_path(root, item).stem}-{route.rsplit('/', 1)[1]}.json"
    with locked(registration, item["session_id"]):
        write_json_private(root / "state/agent-followups" / name, {**_identity(item),
            "registration_path": item["registration_path"], "request_id": str(uuid.uuid4()),
            "route": route, "body": body})
    return True


def observation(registration):
    """The hook's observation of the native process; callers still verify it."""
    base = Path(registration["workspace"]) / ".qorqut"
    if native := read(base / "native-binding.json"):
        return native
    legacy = read(base / "terminal-chat.json")
    if (legacy.get("agent_id") != registration["agent_id"] or legacy.get("workspace") != registration["workspace"]
            or legacy.get("event") == "SessionEnd"):
        return {}
    return {**legacy, "registration_id": registration["registration_id"],
            "owner": f"{legacy['pid']}:{legacy['started']}", "legacy_observation": True}


def current_slots(root, limit=1000):
    """Result slots of current bindings and pending requests; the slot folder is unbounded and never scanned."""
    paths = {}
    for folder in ("state/agent-supervisor", "state/agent-recovery"):
        for source in sorted((root / folder).glob("*.json"))[:limit]:
            try:
                paths[result_path(root, json.loads(source.read_text()))] = None
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                continue
    return list(paths)


class ContextSweep:
    """Delete context slots that a gone owner consumed or that are too old, never an unconsumed one of a live owner.
    A slot is read again only when its (mtime, size) changed."""

    def __init__(self, root, alive, *, max_age=CONTEXT_MAX_AGE, clock=time.time):
        self.root, self.alive, self.max_age, self.clock = Path(root), alive, max_age, clock
        self.known = {}

    def _summary(self, path):
        try:
            value = read(path)
        except (OSError, ValueError):
            value = {}
        return {"consumed": bool(value.get("consumed")),
                **{key: value.get(key) for key in ("owner", "registration_path", "session_id", "request_id")}}

    def _close_dead(self, path, registrations):
        from . import recovery
        from .client import load_registration
        registrations[path] = registrations.get(path) or load_registration(Path(path))
        recovery.close_dead(registrations[path], self.alive)

    def run(self):
        """One pass; the number of slots deleted."""
        try:
            entries = list(os.scandir(self.root / "state/agent-context"))
        except OSError:
            return 0
        removed, now, seen, registrations = 0, self.clock(), set(), {}
        for entry in entries:
            if not entry.name.endswith(".json") or entry.is_symlink():
                continue
            seen.add(entry.name)
            try:
                status = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            signature = status.st_mtime_ns, status.st_size
            known = self.known.get(entry.name)
            if known is None or known[0] != signature:
                known = self.known[entry.name] = signature, self._summary(Path(entry.path))
            summary = known[1]
            owner, consumed = summary["owner"], summary["consumed"]
            live = isinstance(owner, str) and bool(self.alive(owner))
            if live and not consumed or not (consumed and not live or now - status.st_mtime > self.max_age):
                continue
            if not self._delete(Path(entry.path), signature, summary):
                continue
            removed += 1
            seen.discard(entry.name)
            self.known.pop(entry.name, None)
            if not live and isinstance(summary["registration_path"], str) and isinstance(summary["session_id"], str):
                try:
                    self._close_dead(summary["registration_path"], registrations)
                except (OSError, ValueError, KeyError, DomainError):
                    pass
        for name in set(self.known) - seen:
            del self.known[name]
        self.close_dead_episodes(registrations)
        return removed

    def close_dead_episodes(self, registrations):
        for source in sorted((self.root / "state/agent-supervisor").glob("*.json"))[:1000]:
            try:
                self._close_dead(json.loads(source.read_text())["registration_path"], registrations)
            except (OSError, ValueError, KeyError, TypeError, DomainError):
                continue

    def _delete(self, path, signature, summary):
        """Delete under the session's recovery lock, only if the slot is still the judged one."""
        from .client import load_registration
        guard = nullcontext()
        try:
            if isinstance(summary["registration_path"], str) and isinstance(summary["session_id"], str):
                registration = load_registration(Path(summary["registration_path"]))
                if Path(registration["workspace"]).is_dir():  # a lock must not recreate a removed workspace
                    guard = locked(registration, summary["session_id"])
        except (OSError, ValueError, KeyError, DomainError):
            pass
        try:
            with guard:
                status = path.stat()
                if (status.st_mtime_ns, status.st_size) != signature:
                    return False
                path.unlink()
                return True
        except OSError:
            return False
