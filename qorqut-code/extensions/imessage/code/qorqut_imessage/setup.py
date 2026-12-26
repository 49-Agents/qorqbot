"""Turning iMessage on. There is no code to scan and no key: the owner presses Turn on, or asks Ordubashy, and this checks the
two permissions macOS gives (reading Messages needs Full Disk Access, sending needs Automation). Qorqbot never changes
them; a missing one is said with where to switch it on, and nothing is saved until both are there."""

from __future__ import annotations

from qorqut.extensions import SetupStatus
from qorqut_operations.contracts import DomainError
from qorqut_whatsapp.setup import RuntimeHost as WhatsAppHost

from . import ID, SEND, sender, store

NO_ORDUBASHY = "iMessage is turned on for the owner's Ordubashy, and there is none yet."


class RuntimeHost(WhatsAppHost):
    """What turning on needs from the running installation: the Ordubashy, the send worker and the owner's grant."""
    operation, prefix, label = SEND, ID, "iMessage"


class Setup:
    """The extension's ``setup_handler``. ``check`` asks Messages once, which makes macOS ask the owner the first time."""

    def __init__(self, operations, host, *, check=sender.check):
        self.operations, self.host, self.check = operations, host, check

    def status(self) -> SetupStatus:
        try:
            if self.operations.settings() is None:
                return SetupStatus("not_set_up")
            self.operations.messages().check()
        except DomainError as problem:
            return SetupStatus("needs_attention", problem.message)
        return SetupStatus("ready")

    def start(self, request) -> SetupStatus:
        try:
            agent_id = self.host.coordinator()
            if not agent_id:
                raise DomainError("operation_unavailable", NO_ORDUBASHY)
            self.operations.messages().check()
            self.check()
            self.host.register_worker()
            self.host.grant(agent_id)        # a deny the owner already set is kept
            store.save(self.operations.root, agent_id)
        except DomainError as problem:
            return SetupStatus("needs_attention", problem.message)
        return SetupStatus("ready")

    def accept(self, values) -> SetupStatus:
        return self.status()

    def image(self):
        return None

    def cancel(self) -> SetupStatus:
        return self.disconnect()

    def disconnect(self) -> SetupStatus:
        store.forget(self.operations.root)
        return SetupStatus("not_set_up")
