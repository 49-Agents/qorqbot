"""The only code that writes into a session. ``checkpoint`` is called once, before the first input; whatever happens after it is
``submitted`` or ``uncertain`` unless the host itself said that it took nothing. No outcome carries the text."""

from __future__ import annotations

import json
from pathlib import Path
import uuid

from qorqut import account_state

from . import commands
from .contracts import OwnerInputOutcome, PROVIDER_RUNTIMES

EXIT = "/exit"
# A host that rejects with one of these took nothing; it may be asked again.
BUSY_REASONS = frozenset({"session_starting", "session_closing", "session_closed", "turn_running", "host_busy"})
_SESSION_COLUMNS = {"conversation_id": "conversation_id", "pid": "process_pid", "started": "process_started", "owner": "owner"}


def _deferred(reason, receipt=None):
    return OwnerInputOutcome("deferred", reason, receipt)


def _failed(reason, receipt=None):
    return OwnerInputOutcome("failed", reason, receipt)


def _uncertain(reason, receipt):
    return OwnerInputOutcome("uncertain", reason, receipt)


def _submitted(reason, receipt):
    return OwnerInputOutcome("submitted", reason, receipt)


def _ask(hosts, call, *args, **options):
    """``(reply, None)``, or ``(None, error)`` when the host could not be reached; any other error is raised."""
    try:
        return call(*args, **options), None
    except Exception as error:
        if not hosts.is_host_error(error):
            raise
        return None, error


def _unwritten(error) -> bool:
    return getattr(error, "sent", True) is False


def _unreachable(error) -> str:
    return "session_closed" if getattr(error, "reason", None) in ("no_host", "not_running") else "host_unverified"


def _lost(hosts, error) -> str:
    return "host_timeout" if hosts.is_timeout(error) else "host_connection_lost"


def _serves(identity, session) -> bool:
    return all(identity[name] == session.get(column) for name, column in _SESSION_COLUMNS.items())


class TerminalAdapter:
    """``backend`` returns the host's terminal backend, or None."""

    name = "terminal"

    def __init__(self, backend):
        self._backend = backend

    def submit(self, profile: dict, session: dict, text: str, *, steer: bool, echo: bool, checkpoint,
               replace_composer=False) -> OwnerInputOutcome:
        backend = self._backend()
        if backend is None:
            return _deferred("terminal_unavailable")
        workdir = Path(profile["workspace"], ".qorqut/chat-input")
        try:
            workdir.mkdir(mode=0o700, parents=True, exist_ok=True)
        except OSError:
            return _deferred("terminal_unavailable")
        # The client that runs in the terminal decides the composer rules, not the one the profile names.
        registered = {**json.loads(profile["profile_json"]), "runtime": PROVIDER_RUNTIMES[session["provider"]]}
        return backend.owner_input({**profile, "profile_json": json.dumps(registered)}, commands.delivery_text(text),
                                   workdir=workdir, checkpoint=checkpoint, require_paste_echo=echo or replace_composer,
                                   allow_busy=steer, replace_composer=replace_composer)


class ManagedAdapter:
    """``managed`` is the managed runtime, a callable that returns it, or None while there is none."""

    name = "managed"

    def __init__(self, managed, *, new_uuid=None):
        self._managed, self._new_uuid = managed, new_uuid

    def submit(self, profile: dict, session: dict, text: str, *, steer: bool, echo: bool, checkpoint,
               replace_composer=False) -> OwnerInputOutcome:
        from qorqut.managed_runtime import clients, manager as hosts
        if commands.session_command(text) is not None:
            return _failed("session_command")
        client = clients.by_provider(session.get("provider"))
        if client is None:
            return _failed("unsupported_runtime")
        if not clients.available(client):
            return _failed("driver_unavailable")
        managed = self._managed
        if callable(managed) and not hasattr(managed, "handle"):
            managed = managed()
        if managed is None:
            return _deferred("session_closed")
        agent_id = profile["agent_id"]
        try:
            host = managed.handle(agent_id)
        except hosts.HostUnverified:
            return _deferred("host_unverified")
        if host is None:
            return _deferred("session_closed")
        closing = text.strip() == EXIT
        refused = self._refusal(hosts, host, agent_id, session, steer, closing)
        if refused is not None:
            return refused
        try:
            checkpoint()
        except Exception:
            return _deferred("checkpoint_failed")
        receipt = {"client": clients.receipt_client(client), "transport": "managed"}
        if closing:
            return self._close(hosts, host, {**receipt, "closed": True})
        command = commands.codex_command(text) if client == "codex" else None
        if command is not None:
            return self._command(hosts, host, {**receipt, "command": command[0]}, *command)
        # The message that opened the session has reached the host already; under its own uuid it is not typed twice.
        staged = getattr(managed, "staged_uuid", None)
        message_uuid = staged and staged(agent_id, text) or str((self._new_uuid or uuid.uuid4)())
        receipt.update(message_uuid=message_uuid, queued=False)
        reply, error = _ask(hosts, host.client.send, text, message_uuid, steer)
        outcome = (self._replied(reply, receipt) if error is None else
                   self._unanswered(hosts, managed, agent_id, session, error, receipt))
        if outcome.status == "submitted" and staged is not None and hasattr(managed, "unstage"):
            managed.unstage(agent_id, text)
        return outcome

    @staticmethod
    def _refusal(hosts, host, agent_id, session, steer, closing) -> OwnerInputOutcome | None:
        if host.client is None:
            return _deferred("session_starting")
        status, error = _ask(hosts, host.client.status)
        if error is not None:
            return _deferred(_unreachable(error))
        if not isinstance(status, dict) or status.get("status") not in (None, "ok"):
            return _deferred("host_unverified")
        identity, state = hosts.identity_of(agent_id, status), status.get("state")
        if state == "failed":
            return _failed("driver_unavailable")
        if state in ("closed", "starting") or state == "closing" and not closing:
            return _deferred(f"session_{state}")
        if not _serves(identity, session):
            return _deferred("stale_session")
        if closing:
            return None
        # A producer that does not steer (broadcast, direct messages) waits for a running turn; the owner's Chat and
        # Telegram, nudges and recovery steer and are accepted mid-turn.
        if not steer and status.get("phase") in hosts.WORKING:
            return _deferred("turn_running")
        # At its usage limit a client takes the message and refuses the turn, so the input waits here.
        hosts.feed_account_state(agent_id, hosts.view_of(host, status))
        return _deferred("usage_limit") if account_state.held(agent_id) else None

    @staticmethod
    def _close(hosts, host, receipt) -> OwnerInputOutcome:
        reply, error = _ask(hosts, host.client.close, "graceful")
        if error is not None:
            return _deferred(_unreachable(error)) if _unwritten(error) else _uncertain(_lost(hosts, error), receipt)
        if isinstance(reply, dict) and reply.get("status") == "rejected":
            return _deferred(reply.get("reason") or "session_closed", receipt)
        return _submitted("session_closing", receipt)

    @staticmethod
    def _command(hosts, host, receipt, name, arguments) -> OwnerInputOutcome:
        reply, error = _ask(hosts, host.client.command, name, **arguments)
        if error is not None:
            return _deferred(_unreachable(error)) if _unwritten(error) else _uncertain(_lost(hosts, error), receipt)
        if not isinstance(reply, dict):
            return _uncertain("host_connection_lost", receipt)
        if reply.get("status") == "rejected":
            return _deferred(reply.get("reason") if reply.get("reason") in BUSY_REASONS else "command_unsupported", receipt)
        if reply.get("status") != "ok":
            return _failed("command_refused", receipt)
        return _submitted("command_accepted", receipt) if reply.get("accepted") else _deferred("turn_running", receipt)

    @staticmethod
    def _replied(reply, receipt) -> OwnerInputOutcome:
        status = reply.get("status") if isinstance(reply, dict) else None
        if status == "rejected":
            reason = reply.get("reason")
            return _deferred("host_never_received" if reason == "fenced" else reason if reason in BUSY_REASONS else "host_rejected",
                             receipt)
        if status != "ok":
            return _uncertain("host_connection_lost", receipt)
        queued = reply.get("mode") == "queued"
        seen = ("accepted_by_host" if reply.get("duplicate") else "queued_mid_turn" if queued else
                "processing_confirmed" if reply.get("turn_started") else "processing_not_confirmed")
        return _submitted(seen, {**receipt, "queued": queued})

    @staticmethod
    def _unanswered(hosts, managed, agent_id, session, error, receipt) -> OwnerInputOutcome:
        """The host is asked once, with a fence: it has this uuid, or will never accept it."""
        if _unwritten(error):
            return _deferred(_unreachable(error), receipt)
        if getattr(error, "reason", None) == "refused":
            return _deferred("host_unverified", receipt)
        unknown, message_uuid = _uncertain(_lost(hosts, error), receipt), receipt["message_uuid"]
        try:
            host = managed.handle(agent_id)
        except hosts.HostUnverified:
            return unknown
        if host is None:
            # The host writes its ledger before anything reaches the client: what is not in it was never sent.
            ledger = getattr(managed, "sent_before_exit", None)
            absent = ledger is not None and ledger(agent_id, message_uuid) in ("absent", "fenced")
            return _deferred("session_closed", receipt) if absent else unknown
        if host.client is None:
            return unknown
        if not _serves(host.identity, session):
            return _uncertain("session_changed", receipt)
        found, failure = _ask(hosts, host.client.lookup, message_uuid, True)
        if failure is not None or not isinstance(found, dict) or found.get("status") != "ok":
            return unknown
        if found.get("seen"):
            return _submitted("accepted_by_host", {**receipt, "queued": found.get("mode") == "queued"})
        return _deferred("host_never_received", receipt) if found.get("fenced") else unknown
