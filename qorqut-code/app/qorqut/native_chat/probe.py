"""The hook's marker names an agent's session; it is a claim that counts only once the live process and its host agree."""

from __future__ import annotations

from dataclasses import dataclass
import json
import logging
from pathlib import Path
import re

from qorqut_operations.contracts import DomainError
from qorqut.bootstrap import codex_session
from qorqut.bootstrap.client import path_has_symlink
from qorqut.bootstrap.terminal_chat import CODEX_SUFFIX, NATIVE_IDENTITY
from qorqut.bootstrap.transcript_snapshot import SESSION_ID
from qorqut_system import platform, processes as _processes

from .contracts import RUNTIME_PROVIDERS

LOG = logging.getLogger(__name__)
MARKER = ".qorqut/terminal-chat.json"
BINDING = ".qorqut/native-binding.json"
REGISTRATION = ".qorqut/registration.json"
ACTIVITY = ".qorqut/activity"

REASON_LIVE = "live"
REASON_NO_MARKER = "no_session"
REASON_CAPTURE_DISABLED = "capture_disabled"
REASON_CAPTURE_NOT_READY = "capture_not_ready"
REASON_SESSION_END = "session_end"
REASON_PROCESS_GONE = "process_gone"
REASON_UNSUPPORTED = "native_only"
REASON_UNSUPPORTED_RUNTIME = "unsupported_runtime"


@dataclass(frozen=True)
class Observation:
    agent_id: str
    runtime: str
    provider: str
    conversation_id: str
    transcript_path: str | None
    pid: int
    started: str  # start ticks of the process
    transport: str
    owner: str | None
    working: bool = False
    capture: bool = True  # the transcript is published
    capture_enabled: bool = True  # the registration's choice; without ``capture`` the transcript is merely not ready
    phase: str | None = None  # of the managed host: starting, idle, working, blocked or closing
    activity: str | None = None
    pending: tuple = ()


@dataclass(frozen=True)
class ProbeResult:
    reason: str
    observation: Observation | None = None  # only for ``live``
    marker: dict | None = None


def _read_json(path: Path, limit=16384) -> dict | None:
    if path_has_symlink(path) or not path.is_file() or path.stat().st_size > limit:
        return None
    value = json.loads(path.read_text())
    return value if isinstance(value, dict) else None


def _transcript_matches(runtime: str, session: str, source: Path) -> bool:
    if not source.is_absolute() or ".." in source.parts or path_has_symlink(source):
        return False
    if runtime == "claude-code":
        return source.name == session + ".jsonl"
    rollout = r"rollout-\d{4}-\d\d-\d\dT\d\d-\d\d-\d\d-" + re.escape(session) + CODEX_SUFFIX + r"\.jsonl"
    return re.fullmatch(rollout, source.name) is not None


def _process_argv(pid):
    if platform.family() == "mac":
        from qorqut.process_info import cmdline
        return [arg.encode() for arg in cmdline(pid)]
    return (codex_session.PROC_ROOT / str(pid) / "cmdline").read_bytes().split(b"\0")


def _running(pid, started) -> bool:
    return not _processes.is_zombie(pid) and _processes.start_token(pid) == started


class SessionProbe:
    def __init__(self, *, marker_reader=None, process_probe=None, managed=None, terminal_backend=None, terminal_mode=None):
        self._managed = managed
        self._backend = terminal_backend or (lambda: None)
        self._terminal_mode = terminal_mode or (lambda: False)
        self._marker_reader = marker_reader or self._read_marker
        self._injected_probe = process_probe
        self._process_probe = process_probe or self._verify_process

    def observe(self, profile: dict) -> ProbeResult:
        terminal = bool(self._terminal_mode())
        data = profile["profile_json"]
        data = json.loads(data) if isinstance(data, str) else data
        if not isinstance(data, dict) or data.get("runtime") not in RUNTIME_PROVIDERS:
            return ProbeResult(REASON_UNSUPPORTED_RUNTIME)
        try:
            marker = self._marker_reader(profile)
        except (OSError, ValueError, DomainError):
            marker = None
        if not marker:
            return ProbeResult(REASON_NO_MARKER)
        if terminal and marker.get("runtime") != "claude-code":  # the running client decides, not the profile
            return ProbeResult(REASON_UNSUPPORTED_RUNTIME, marker=marker)
        if marker.get("event") == "SessionEnd":
            return ProbeResult(REASON_SESSION_END, marker=marker)
        verify = (self._injected_probe or self._verify_terminal) if terminal else self._process_probe
        try:
            verified = verify(profile, dict(marker))
        except DomainError as error:
            from qorqut.transport.agent_terminal_control import NATIVE_ONLY
            return ProbeResult(REASON_UNSUPPORTED if terminal and error.message == NATIVE_ONLY else REASON_PROCESS_GONE, marker=marker)
        except (OSError, ValueError, KeyError, IndexError, AttributeError):
            verified = None
        if not verified:
            return ProbeResult(REASON_PROCESS_GONE, marker=marker)
        host = {} if terminal else self._managed_state(profile)
        capture = bool(marker.get("capture"))
        return ProbeResult(REASON_LIVE, Observation(
            agent_id=profile["agent_id"], runtime=marker["runtime"], provider=RUNTIME_PROVIDERS[marker["runtime"]],
            conversation_id=marker["session_id"], transcript_path=marker.get("transcript_path"), pid=int(marker["pid"]),
            started=str(marker["started"]), transport=verified["transport"], owner=verified.get("owner"),
            working=self._working(profile, marker) or host.get("phase") in ("working", "blocked"), capture=capture,
            capture_enabled=bool(marker.get("capture_enabled", capture)), **host), marker)

    def _managed_state(self, profile: dict) -> dict:
        if self._managed is None:
            return {}
        try:
            snapshot = self._managed.snapshot(profile["agent_id"])
        except Exception:
            LOG.debug("Managed session state is unavailable for %s", profile["agent_id"], exc_info=True)
            return {}
        if not isinstance(snapshot, dict):
            return {}
        texts = {name: snapshot[name] if isinstance(snapshot.get(name), str) else None for name in ("phase", "activity")}
        pending = snapshot.get("pending")
        return {**texts, "pending": tuple(item for item in pending if isinstance(item, dict))
                if isinstance(pending, (list, tuple)) else ()}

    @staticmethod
    def _read_marker(profile: dict):
        """While capture is off or not published yet, the binding marker names the same session without a transcript."""
        workspace = Path(profile["workspace"])
        config = _read_json(workspace / REGISTRATION)
        if not config or config.get("agent_id") != profile["agent_id"]:
            return None
        enabled = config.get("capture_transcripts") is True
        bound = _valid(_read_json(workspace / BINDING), profile)
        if bound and bound.get("registration_id") not in (None, config.get("registration_id")):
            bound = None
        if enabled:
            marker = _valid(_read_json(workspace / MARKER), profile, transcript=True)
            if marker and (bound is None or all(marker.get(key) == bound.get(key) for key in NATIVE_IDENTITY)):
                return {**marker, "capture": True, "capture_enabled": True}
        return bound and {**bound, "transcript_path": None, "capture": False, "capture_enabled": enabled}

    def _is_the_hosted_client(self, profile: dict, marker: dict, owner) -> bool:
        """The agent can write the marker, and its subprocesses descend from the host too: only what the host reports counts."""
        identity_of = getattr(self._managed, "identity", None)
        identity = identity_of(profile["agent_id"]) if callable(identity_of) else None
        return (isinstance(identity, dict) and type(identity.get("pid")) is int and isinstance(identity.get("started"), str)
                and (identity["pid"], identity["started"]) == (int(marker["pid"]), str(marker["started"]))
                and identity.get("conversation_id") in (None, marker.get("session_id"))
                and isinstance(identity.get("owner"), str) and identity["owner"] == owner)

    def _verify_process(self, profile: dict, marker: dict) -> dict | None:
        pid = int(marker["pid"])
        if not _running(pid, marker["started"]) or self._managed is None or marker["runtime"] not in RUNTIME_PROVIDERS:
            return None
        try:
            hit = self._managed.verify(profile, marker)
            if (not hit or not self._is_the_hosted_client(profile, marker, hit.get("owner"))
                    or marker["runtime"] == "codex" and not self._serves_thread(pid, marker["session_id"])):
                return None
        except Exception:
            LOG.debug("Managed host verification failed for %s", profile["agent_id"], exc_info=True)
            return None
        return {"transport": "managed", "owner": hit["owner"]} if hit.get("transport") == "managed" else None

    @staticmethod
    def _serves_thread(pid: int, session: str) -> bool:
        """macOS cannot show locks."""
        return codex_session.runs_app_server(_process_argv(pid)) and (
            platform.family() == "mac" or codex_session.thread_owner(pid, session, home=False) is not None)

    def _verify_terminal(self, profile: dict, marker: dict) -> dict | None:
        pid = int(marker["pid"])
        backend = self._backend() if _running(pid, marker["started"]) and marker["runtime"] == "claude-code" else None
        if backend is None:
            return None
        broker, _, session, _, _ = backend.selected(profile)
        code, output = broker.tmux("list-panes", "-t", "=" + session, "-F", "#{pane_pid}")
        panes = output.split()
        if code or len(panes) != 1 or _processes.process_group(pid) != _processes.foreground_group(int(panes[0])):
            return None
        for _ in range(24):
            if pid == int(panes[0]):
                return {"transport": "terminal", "owner": None}
            pid = int(_processes.parent_pid(pid))
            if pid <= 1:
                break
        return None

    @staticmethod
    def _working(profile: dict, marker: dict) -> bool:
        try:
            activity = _read_json(Path(profile["workspace"]) / ACTIVITY / (marker["session_id"] + ".json"), 8192)
            written = activity.get("owner")
            if marker["runtime"] == "codex":
                written = codex_session.owner_process(written)
            return (activity.get("state") == "running" and written == f"{marker['pid']}:{marker['started']}"
                    and all(activity.get(key) == marker[key] for key in ("agent_id", "session_id", "runtime")))
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return False


def _valid(marker: dict | None, profile: dict, *, transcript: bool = False) -> dict | None:
    if not marker:
        return None
    session, runtime, path = marker.get("session_id"), marker.get("runtime"), marker.get("transcript_path")
    valid = (marker.get("agent_id") == profile["agent_id"] and marker.get("workspace") == profile["workspace"]
             and runtime in RUNTIME_PROVIDERS and isinstance(session, str) and SESSION_ID.fullmatch(session)
             and isinstance(marker.get("pid"), int) and isinstance(marker.get("started"), str)
             and (not transcript or isinstance(path, str) and _transcript_matches(runtime, session, Path(path))))
    return marker if valid else None
