"""The attachment of an agent's tmux pane to its selected conversation, for older clients (Terminals mode, Claude Code only)."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
import subprocess
import time

from qorqut_operations.contracts import DomainError
from qorqut_system import platform as _platform, private_files
from qorqut.bootstrap import features
from qorqut.managed_runtime import mode
from qorqut.transport.agent_terminal_control import NATIVE_ONLY, TERMINAL_MODE_OFF, start_flags

from . import liveness, selection, store
from .probe import REASON_LIVE, REASON_UNSUPPORTED, REASON_UNSUPPORTED_RUNTIME
from .references import UUID

ATTACHED, RECONNECTING, DISCONNECTED, MISMATCH, UNSUPPORTED = (
    "attached", "reconnecting", "disconnected", "mismatch", "unsupported")
ACTION_RECONNECT, ACTION_SELECT = "reconnect", "select_candidate"
MODE_SELECTED, MODE_FIRST_LAUNCH, MODE_UNMANAGED = "selected", "first_launch", "unmanaged"

# How long a typed resume counts as launching: before the shell runs it, and before its client registers.
SHELL_LAUNCH_SECONDS = 6
CLIENT_LAUNCH_SECONDS = 90
STOP_WAIT_SECONDS = 5
LAUNCHER_LOOKUP_SECONDS = 5
PROC_ROOT = Path("/proc")


def _view(agent_id, chosen, state, reason, detail, *, action=None, observed=None, candidate=None, token=None, mode=None,
          auto_reconnect=False) -> dict:
    return {"agent_id": agent_id, "state": state, "reason": reason, "detail": detail, "action": action,
            "mode": mode or (MODE_FIRST_LAUNCH if chosen is None else MODE_SELECTED),
            "selection": chosen and chosen.public(terminal=True),
            "observed": observed, "candidate": candidate, "token": token, "auto_reconnect": auto_reconnect}


def _idle_shell(pane: dict) -> bool:
    return pane["state"] == "present" and pane["kind"] == "shell"


def _shell_process(pid: int):
    """Its executable, arguments, environment and working directory."""
    if _platform.family() == "mac":
        from qorqut import process_info
        before = process_info.start_token(pid)
        found = str(process_info.exe(pid)), process_info.cmdline(pid), process_info.environ(pid), str(process_info.cwd(pid))
        if process_info.start_token(pid) != before:
            raise ValueError("the process changed")
        return found
    root = PROC_ROOT / str(pid)
    argv, environment = ([item for item in (root / name).read_bytes().decode("utf-8").split("\0") if item]
                         for name in ("cmdline", "environ"))
    return (private_files.read_link(root / "exe"), argv, dict(item.split("=", 1) for item in environment if "=" in item),
            private_files.read_link(root / "cwd"))


def effective_executable(client: str, shell_pid: int) -> str:
    """What the pane's shell will run for ``client``. The same shell is asked, because its startup files decide its PATH;
    ``type -P`` skips its function of the same name."""
    unsupported = DomainError("unsupported_runtime", "The terminal's launcher for this client cannot be established")
    try:
        executable, argv, environment, cwd = _shell_process(shell_pid)
        if Path(executable).name != "bash" or not {"--rcfile", "-i"} <= set(argv):
            raise unsupported
        found = subprocess.run([executable, *argv[1:], "-c", f"type -P {client}"], stdin=subprocess.DEVNULL, capture_output=True,
                               text=True, timeout=LAUNCHER_LOOKUP_SECONDS, env=environment, cwd=cwd)
    except (OSError, ValueError, subprocess.SubprocessError):
        raise unsupported from None
    path = ([line.strip() for line in found.stdout.splitlines() if line.strip()] or [""])[-1]
    if found.returncode or not path.startswith("/") or not os.access(path, os.X_OK):
        raise unsupported
    return path


class AttachmentService:
    """The caller authorizes."""

    def __init__(self, runtime, probe, locks):
        self.runtime, self.probe, self.locks = runtime, probe, locks
        self._launches: dict[str, tuple[str, str, float]] = {}  # revision, pane id and time of the last typed resume

    def _backend(self):
        return getattr(self.runtime, "terminal_backend", None)

    def _require_terminals(self) -> None:
        paths = getattr(self.runtime, "paths", None)
        if mode.switching(paths):
            raise DomainError("runtime_switching", "Agents are being switched. Try again in a minute.", retryable=True)
        if not mode.is_terminal(paths):
            raise DomainError("terminal_mode_off", TERMINAL_MODE_OFF)

    def _load(self, agent_id: str):
        """A selection that a terminal cannot resume (not Claude Code) is none."""
        with self.runtime.database.read() as uow:
            profile = store.active_profile(uow.connection, agent_id, self.runtime.paths)
            chosen = selection.selected(uow.connection, agent_id) if profile is not None else None
        if chosen is not None:
            client_of = getattr(self._backend(), "terminal_client", None)
            if chosen.provider != "claude" or client_of is not None and client_of(profile) is None:
                chosen = None
        return profile, chosen

    def _authorized(self, agent_id, revision, message):
        profile, chosen = self._load(agent_id)
        if (chosen and chosen.revision) != revision:
            raise DomainError("revision_conflict", message)
        return profile, chosen

    def revision(self, agent_id: str) -> str | None:
        chosen = self._load(agent_id)[1]
        return chosen and chosen.revision

    def state(self, agent_id: str) -> dict:
        profile, chosen = self._load(agent_id)
        if profile is None:
            return _view(agent_id, None, UNSUPPORTED, "not_a_native_agent", "This agent has no native conversation",
                         mode=MODE_UNMANAGED)
        return self._evaluate(profile, chosen)

    def check_input(self, agent_id: str, token) -> None:
        """Refuse terminal input not meant for the present attachment; without a selection the pane is a plain shell."""
        view = self.state(agent_id)
        if view["mode"] != MODE_SELECTED:
            return
        if view["state"] != ATTACHED:
            raise DomainError("terminal_not_attached", view["detail"] or "The terminal is not showing the selected conversation")
        if not isinstance(token, str) or token != view["token"]:
            raise DomainError("terminal_changed", "The terminal changed; reconnect to the selected conversation")

    def guarded(self, agent_id: str, token, action):
        with self.locks(agent_id):
            self.check_input(agent_id, token)
            return action()

    def _evaluate(self, profile: dict, chosen) -> dict:
        agent_id = profile["agent_id"]

        def view(state, reason, detail, **more):
            return _view(agent_id, chosen, state, reason, detail, **more)

        if not mode.is_terminal(getattr(self.runtime, "paths", None)):
            return view(UNSUPPORTED, "managed", "Qorqbot runs this agent; it has no terminal to attach", mode=MODE_SELECTED)
        observed = self.probe.observe(profile)
        live = observed.observation if observed.reason == REASON_LIVE else None
        relation, candidate = selection.relation(chosen, live), None
        if relation == selection.CANDIDATE:
            candidate = {name: getattr(live, name) for name in ("provider", "conversation_id", "transport")}
        if observed.reason in (REASON_UNSUPPORTED, REASON_UNSUPPORTED_RUNTIME):
            return view(UNSUPPORTED, observed.reason, "This agent's native session cannot be attached here")
        if chosen is None:
            return view(DISCONNECTED, selection.REASON_NO_SELECTION, "No conversation is selected for this agent yet",
                        action=ACTION_SELECT if candidate else None, candidate=candidate)
        backend = self._backend()
        if backend is None:
            return view(UNSUPPORTED, "terminal_unavailable", "Host terminal control is unavailable")
        try:
            pane = backend.pane_observation(profile, chosen.provider)
        except DomainError as error:
            if error.message == NATIVE_ONLY:
                return view(UNSUPPORTED, "native_only", "Attaching needs this agent's native session on the host")
            return view(DISCONNECTED, "unverifiable", "The terminal cannot be verified right now", candidate=candidate)
        if candidate is not None:
            return view(MISMATCH, selection.REASON_CANDIDATE, "Another conversation is running in the terminal; select it to use it, "
                        "or reconnect the selected one after it stops", action=ACTION_SELECT, candidate=candidate)
        state = liveness.of_binding(chosen.binding)
        if state == liveness.UNKNOWN:
            return view(DISCONNECTED, "unverifiable", "The selected conversation's process cannot be verified right now")
        if state == liveness.ALIVE:
            found = pane.get("client")
            if (relation == selection.HELD and live.transport == "terminal" and pane.get("kind") == "client" and found
                    and (found["pid"], found["started"]) == (live.pid, live.started)):
                parts = agent_id, chosen.revision, pane["pane_id"], str(live.pid), live.started, "terminal"
                return view(ATTACHED, "verified", "Claude Code is showing the selected conversation",
                            observed={"client": chosen.provider, "pane_id": pane["pane_id"], "pid": live.pid, "started": live.started,
                                      "transport": "terminal"},
                            token=hashlib.sha256("\0".join(parts).encode()).hexdigest()[:32])
            return view(MISMATCH, "selected_not_in_terminal",
                        "The selected conversation is running but is not the foreground client of this agent's terminal")
        if relation == selection.PENDING:
            return view(RECONNECTING, selection.REASON_PENDING, "The resumed conversation is registering")
        # The selected process is gone: a resume needs no pane, or one whose shell is idle.
        kind = "shell" if pane["state"] == "absent" else pane["kind"]
        launched = self._launches.get(agent_id)
        grace = {"shell": SHELL_LAUNCH_SECONDS, "client": CLIENT_LAUNCH_SECONDS}.get(kind, 0)
        if (pane["state"] == "present" and launched is not None and launched[:2] == (chosen.revision, pane.get("pane_id"))
                and time.monotonic() - launched[2] < grace):
            return view(RECONNECTING, "launching", "Resuming the selected conversation")
        if kind == "shell":
            return view(DISCONNECTED, "not_running", "The selected conversation is not running", action=ACTION_RECONNECT,
                        auto_reconnect=chosen.desired_state == "running")
        if kind == "client":
            return view(MISMATCH, "unverified_client", "A client is running here that cannot be verified as the selected conversation")
        return view(MISMATCH, "other_program", "Another program is running in this agent's terminal")

    def reconnect(self, agent_id: str, expected_revision) -> dict:
        self._require_terminals()
        with self.locks(agent_id):
            profile, chosen = self._load(agent_id)
            if profile is None:
                raise DomainError("not_found", "Select an active registered agent")
            if chosen is None:
                raise DomainError("selection_required",
                                  "No conversation is selected for this agent yet; start the agent in its terminal first")
            if chosen.revision != expected_revision:
                raise DomainError("revision_conflict", "The selected conversation changed; reload and try again")
            view = self._evaluate(profile, chosen)
            if view["state"] in (ATTACHED, RECONNECTING):
                return view
            if view["action"] != ACTION_RECONNECT:
                raise DomainError("invalid_transition", view["detail"] or "The terminal cannot be reconnected")
            self._launch(profile, chosen, expected_revision)
            return self._evaluate(profile, chosen)

    def resume_selected(self, agent_id: str, authorized) -> str | None:
        """``authorized``: the revision read before the old pane was touched. None when nothing was selected then: the caller's
        own first launch applies."""
        self._require_terminals()
        with self.locks(agent_id):
            deadline = time.monotonic() + STOP_WAIT_SECONDS
            while True:
                profile, chosen = self._authorized(agent_id, authorized,
                                                   "The selected conversation changed during the restart; nothing was started")
                if chosen is None:
                    return None
                view = self._evaluate(profile, chosen)
                if view["action"] == ACTION_RECONNECT:
                    break
                if view["state"] == ATTACHED:
                    return "Claude Code is already showing the selected conversation"
                if view["reason"] != "selected_not_in_terminal" or time.monotonic() >= deadline:
                    raise DomainError("invalid_transition", view["detail"] or "The selected conversation cannot be resumed")
                time.sleep(.2)
            self._launch(profile, chosen, authorized)
            return ("Claude Code resume of the selected conversation submitted; "
                    "readiness is not confirmed and no role was bootstrapped")

    def _command(self, chosen, shell_pid: int, profile: dict) -> str:
        if not UUID.fullmatch(chosen.conversation_id):
            raise DomainError("invalid_transition", "The selected conversation id is not resumable")
        if not features.probe(effective_executable("claude", shell_pid)).get("resume"):
            raise DomainError("unsupported_runtime", "The installed Claude Code does not document --resume")
        return f"claude --resume {chosen.conversation_id}" + start_flags(self.runtime.paths, profile)

    def _launch(self, profile: dict, chosen, authorized: str) -> None:
        """Type the resume command under the agent's lock, checking selection and pane again before every key."""
        agent_id, backend = profile["agent_id"], self._backend()
        if backend is None:
            raise DomainError("operation_unavailable", "Host terminal control is unavailable")
        broker = backend.selected(profile)[0]
        first = backend.pane_observation(profile, chosen.provider)
        if not _idle_shell(first):
            raise DomainError("invalid_transition", "The terminal is not an idle shell")
        command = self._command(chosen, first["pane_pid"], profile)

        def send(failure, *keys):
            self._authorized(agent_id, authorized, "The selected conversation changed; nothing was typed")
            current = self._backend().pane_observation(profile, chosen.provider)
            if not _idle_shell(current) or any(
                    first[key] != current[key] for key in ("session_id", "pane_id", "pane_pid", "shell_started")):
                raise DomainError("invalid_transition", "The terminal changed; nothing was typed")
            if "-l" in keys:
                self._launches[agent_id] = chosen.revision, first["pane_id"], time.monotonic()
            # The observed pane itself: a session name may have been reused.
            if broker.tmux("send-keys", "-t", first["pane_id"], *keys)[0]:
                raise DomainError("operation_failed", failure)

        send("Could not prepare shell input", "C-u")
        send("Could not enter the resume command", "-l", command)
        send("Resume submission could not be confirmed", "Enter")
